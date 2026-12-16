import asyncio
import email.utils
import hashlib
import html
import json
import logging
import os
import re
import statistics
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from core.config_loader import cfg
from core.queue_manager import download_display_name, queue_engine
from services.automation_service import AutomationService
from services.cuteftp_service import CuteFTPService
from services.daily_activity_service import series_index_lines
from services.downloader_service import DownloaderService, is_ipt_download
from services.ipt_watch import IPTWatchService
from services.nyaa_release import AUDIO_MISMATCH, DEFAULT_FEED_URL, episode_and_metadata, release_priority


from services.uindex_service import UIndexMonitor


class EZTVTrackerService:
    """RSS watcher for explicitly configured shows and expected SxxEyy releases."""

    QUALITY_KEYS = ("fullhd_h264", "480p", "2160p")
    TORRENT_SOURCES = {"public": "فقط عمومی", "both": "عمومی و خصوصی", "private": "فقط خصوصی"}
    ANIME_QUALITY_KEYS = (*QUALITY_KEYS, "fullhd_x265")
    VIDEO_EXTENSIONS = DownloaderService.VIDEO_EXTENSIONS
    MAX_SEEN_IDS = 2500
    MAX_HISTORY_PER_EPISODE = 20
    MAX_STATUS_ITEMS = 20
    WEEKDAY_LABELS = {
        "Monday": "دوشنبه",
        "Tuesday": "سه‌شنبه",
        "Wednesday": "چهارشنبه",
        "Thursday": "پنج‌شنبه",
        "Friday": "جمعه",
        "Saturday": "شنبه",
        "Sunday": "یکشنبه",
    }

    def __init__(self):
        self._task: asyncio.Task | None = None
        self._running = False
        self.uindex = UIndexMonitor()
        self.ipt_watch = IPTWatchService()
        self._poll_lock = asyncio.Lock()
        self._last_error_notice = 0.0
        self._last_cycle_message = 0.0
        self._remote_quality_cache: dict[str, tuple[float, set[str]]] = {}
        self._remote_listing_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    @staticmethod
    def _workspace() -> Path:
        return Path(cfg.get("paths", "workspace_dir", "./workspace")).resolve()

    @property
    def state_file(self) -> Path:
        path = cfg.data_dir / "_state" / "eztv_tracker_state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def managed_shows_file(self) -> Path:
        """Managed show list is stored separately so Telegram edits never rewrite config.yaml."""
        path = cfg.data_dir / "_state" / "eztv_tracker_shows.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def get_show_entries(self) -> list[dict[str, Any]]:
        if self.managed_shows_file.exists():
            try:
                payload = json.loads(self.managed_shows_file.read_text(encoding="utf-8"))
                if isinstance(payload, list):
                    return [dict(item) for item in payload if isinstance(item, dict)]
            except Exception:
                logging.exception("Could not read managed EZTV show list")
        raw = self.get_config().get("shows", [])
        return [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

    def save_show_entries(self, entries: list[dict[str, Any]]) -> None:
        if not isinstance(entries, list):
            raise TypeError("فهرست سریال‌ها باید یک لیست باشد.")
        temp = self.managed_shows_file.with_suffix(".tmp")
        temp.write_text(
            json.dumps(entries, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp.replace(self.managed_shows_file)

    def get_display_entries(self) -> list[dict[str, Any]]:
        entries = self.get_show_entries()
        state = self._load_state()
        for entry in entries:
            try:
                show = {
                    **entry,
                    "season": int(entry.get("season", 1)),
                    "category": str(entry.get("category", "Series")).strip().title(),
                    "title": str(entry["title"]).strip(),
                    "next_episode": int(entry.get("next_episode", 1)),
                }
                entry["next_episode"] = self._episode_progress(show, state)
            except (KeyError, ValueError, TypeError):
                continue
        return entries

    def migrate_show_state(
        self,
        old_show: dict[str, Any],
        new_show: dict[str, Any],
    ) -> None:
        """Keep release history when a title is renamed without resetting automatic progress."""
        state = self._load_state()
        old_normalized = dict(old_show)
        old_normalized["category"] = str(old_normalized.get("category", "Series")).title()
        old_normalized["title"] = str(old_normalized.get("title", "")).strip()
        new_normalized = dict(new_show)
        new_normalized["category"] = str(new_normalized.get("category", "Series")).title()
        new_normalized["title"] = str(new_normalized.get("title", "")).strip()

        old_state_key = self._show_state_key(old_normalized)
        new_state_key = self._show_state_key(new_normalized)
        old_season = int(old_normalized.get("season", 1))
        new_season = int(new_normalized.get("season", 1))
        old_category = old_normalized["category"]
        new_category = new_normalized["category"]
        old_episode_setting = int(old_normalized.get("next_episode", 1))
        new_episode_setting = int(new_normalized.get("next_episode", 1))

        progress = state.setdefault("progress", {})
        if old_state_key != new_state_key and old_state_key in progress:
            old_progress = progress.pop(old_state_key)
            progress[new_state_key] = old_progress

        same_tracking_scope = old_season == new_season and old_category == new_category
        if old_state_key != new_state_key and same_tracking_scope:
            for section in ("release_history", "rss_matches"):
                values = state.setdefault(section, {})
                for key in list(values):
                    if str(key).startswith(old_state_key + "|"):
                        suffix = str(key)[len(old_state_key):]
                        values[new_state_key + suffix] = values.pop(key)

            old_task_prefix = (
                f"{old_category}|{self._slug(old_normalized['title'])}|S{old_season:02d}E"
            )
            new_task_prefix = (
                f"{new_category}|{self._slug(new_normalized['title'])}|S{new_season:02d}E"
            )
            scheduled = state.setdefault("scheduled_tasks", {})
            for key in list(scheduled):
                if str(key).startswith(old_task_prefix):
                    suffix = str(key)[len(old_task_prefix):]
                    migrated = scheduled.pop(key)
                    if isinstance(migrated, dict):
                        migrated["show_title"] = new_normalized["title"]
                    new_key = new_task_prefix + suffix
                    scheduled[new_key] = migrated

        progress_item = progress.setdefault(new_state_key, {})
        episode_setting_changed = (
            old_episode_setting != new_episode_setting
            or old_season != new_season
            or old_category != new_category
        )
        if episode_setting_changed or "next_episode" not in progress_item:
            progress_item["next_episode"] = new_episode_setting
            progress_item["config_next_episode"] = new_episode_setting
        else:
            progress_item.setdefault("config_next_episode", new_episode_setting)

        self._save_state(state)

    @classmethod
    def weekday_label(cls, value: str | None) -> str:
        key = str(value or "").strip().title()
        return cls.WEEKDAY_LABELS.get(key, "نامشخص")

    def observed_release_weekdays(
        self,
        show: dict[str, Any],
        state: dict[str, Any] | None = None,
    ) -> list[str]:
        state = state or self._load_state()
        identity_prefix = (
            f"{show['category']}|{self._slug(show['title'])}|S"
        )
        counts: dict[str, int] = {}
        for key, timestamps in state.get("release_history", {}).items():
            if not str(key).startswith(identity_prefix) or not isinstance(timestamps, list):
                continue
            for raw in timestamps:
                parsed = self._parse_datetime(str(raw))
                if not parsed:
                    continue
                day = parsed.astimezone(self._timezone()).strftime("%A")
                counts[day] = counts.get(day, 0) + 1
        if not counts:
            return []
        maximum = max(counts.values())
        ordered_days = [
            day for day in self.WEEKDAY_LABELS
            if counts.get(day) == maximum
        ]
        return ordered_days

    def _timezone(self) -> ZoneInfo:
        tz_name = str(cfg.get("eztv_tracker", "timezone", "Asia/Tehran") or "Asia/Tehran")
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            logging.warning("Unknown EZTV tracker timezone %r; falling back to Asia/Tehran", tz_name)
            return ZoneInfo("Asia/Tehran")

    def _load_state(self) -> dict[str, Any]:
        default = {
            "seen_item_ids": [],
            "progress": {},
            "release_history": {},
            "rss_matches": {},
            "scheduled_tasks": {},
            "last_daily_report_date": "",
            "last_feed_check": "",
        }
        if not self.state_file.exists():
            return default
        try:
            loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return default
            for key, value in default.items():
                if key not in loaded or not isinstance(loaded[key], type(value)):
                    loaded[key] = value
            return loaded
        except Exception:
            logging.exception("Could not read EZTV tracker state; starting with empty state")
            return default

    def _save_state(self, state: dict[str, Any]) -> None:
        temp_path = self.state_file.with_suffix(".tmp")
        try:
            temp_path.write_text(
                json.dumps(state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(self.state_file)
        except Exception:
            logging.exception("Could not save EZTV tracker state")

    def get_config(self) -> dict[str, Any]:
        raw = cfg.get("eztv_tracker") or {}
        return raw if isinstance(raw, dict) else {}

    @classmethod
    def quality_keys(cls, category: str) -> tuple[str, ...]:
        return cls.ANIME_QUALITY_KEYS if category == "Anime" else cls.QUALITY_KEYS

    def get_shows(self) -> list[dict[str, Any]]:
        raw_shows = self.get_show_entries()
        if not isinstance(raw_shows, list):
            return []
        result: list[dict[str, Any]] = []
        for raw in raw_shows:
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title", "")).strip()
            try:
                season = int(raw.get("season", 0))
                configured_episode = int(raw.get("next_episode", 1))
            except (TypeError, ValueError):
                continue
            if not title or season < 1 or configured_episode < 1:
                continue
            category = str(raw.get("category", "Series")).strip().title()
            if category not in ("Series", "Anime"):
                category = "Series"
            qualities = [
                str(q).strip().casefold()
                for q in raw.get("qualities", [])
                if str(q).strip().casefold() in self.quality_keys(category)
            ] if isinstance(raw.get("qualities", []), list) else []
            if not qualities:
                continue
            source = str(raw.get("torrent_source", "public"))
            if category == "Series" and source not in self.TORRENT_SOURCES:
                continue
            result.append({
                **raw,
                "title": title,
                "season": season,
                "next_episode": configured_episode,
                "category": category,
                "torrent_source": source if category == "Series" else "public",
                "dual_audio": raw.get("dual_audio") is True,
                "qualities": list(dict.fromkeys(qualities)),
                "aliases": [str(x).strip() for x in raw.get("aliases", []) if str(x).strip()]
                    if isinstance(raw.get("aliases", []), list) else [],
                "release_day": str(raw.get("release_day", "") or "").strip().title(),
                "release_days": list(dict.fromkeys(
                    str(day).strip().title()
                    for day in (
                        raw.get("release_days")
                        if isinstance(raw.get("release_days"), list)
                        else ([raw.get("release_day")] if raw.get("release_day") else [])
                    )
                    if str(day).strip().title() in self.WEEKDAY_LABELS
                )),
                "quality_folders": dict(raw.get("quality_folders", {}))
                    if isinstance(raw.get("quality_folders", {}), dict) else {},
            })
        return result

    @staticmethod
    def _slug(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(value).casefold())

    @classmethod
    def _show_state_key(cls, show: dict[str, Any]) -> str:
        return f"{show['category']}|{cls._slug(show['title'])}|S{show['season']:02d}"

    @staticmethod
    def _episode_tag(season: int, episode: int) -> str:
        return f"S{int(season):02d}E{int(episode):02d}"

    @staticmethod
    def _release_episode(title: str) -> tuple[int, int] | None:
        raw_title = title or ""
        if re.search(
            r"(?i)\bS\d{1,2}E\d{1,3}(?:[-+._ &]+E?\d{1,3}|E\d{1,3})\b",
            raw_title,
        ):
            return None
        patterns = (
            re.compile(r"(?<![A-Z0-9])S(?P<s>\d{1,2})[\s._-]*E(?P<e>\d{1,3})(?!\d)", re.I),
            re.compile(r"(?<!\d)(?P<s>\d{1,2})[xX](?P<e>\d{1,3})(?!\d)"),
        )
        matches = []
        for pattern in patterns:
            matches.extend(pattern.finditer(raw_title))
        if len(matches) != 1:
            return None
        return int(matches[0].group("s")), int(matches[0].group("e"))

    @staticmethod
    def _parse_datetime(raw: str) -> datetime | None:
        value = str(raw or "").strip()
        if not value:
            return None
        try:
            parsed = email.utils.parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except Exception:
            pass
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _local_tag(tag: str) -> str:
        return str(tag).split("}")[-1].split(":")[-1].casefold()

    @classmethod
    def _child_text(cls, element: ET.Element, names: set[str]) -> str:
        for child in list(element):
            if cls._local_tag(child.tag) in names:
                text_value = (child.text or "").strip()
                if text_value:
                    return text_value
                href = child.attrib.get("href", "").strip()
                if href:
                    return href
        return ""

    @classmethod
    def _parse_feed(cls, xml_text: str) -> list[dict[str, Any]]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            # Some feeds publish literal ampersands in titles and magnet URLs.
            cleaned = re.sub(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "", xml_text)
            cleaned = re.sub(
                r"<!\[CDATA\[.*?\]\]>|<!--.*?-->|<\?.*?\?>|&(?![\w:.-]+;|#\d+;|#x[\da-fA-F]+;)",
                lambda match: "&amp;" if match[0] == "&" else match[0],
                cleaned,
                flags=re.DOTALL,
            )
            if cleaned == xml_text:
                raise
            root = ET.fromstring(cleaned)
        if cls._local_tag(root.tag) not in {"rss", "feed", "rdf"}:
            raise ET.ParseError("Expected an RSS or Atom feed")
        entries = [
            node for node in root.iter()
            if cls._local_tag(node.tag) in ("item", "entry")
        ]
        parsed: list[dict[str, Any]] = []
        for item in entries:
            title = cls._child_text(item, {"title"})
            if not title:
                continue

            item_link = ""
            magnet_link = ""
            enclosure_link = ""
            guid = ""
            pubdate_raw = ""
            for child in list(item):
                key = cls._local_tag(child.tag)
                value = (child.text or "").strip()
                href = child.attrib.get("href", "").strip()
                if key == "link" and (value or href):
                    candidate = value or href
                    if candidate.lower().startswith("magnet:"):
                        magnet_link = candidate
                    elif not item_link:
                        item_link = candidate
                elif key in ("magneturi", "magnet_uri"):
                    magnet_link = value or href or magnet_link
                elif key == "enclosure":
                    enclosure_link = child.attrib.get("url", "").strip() or value
                elif key in ("guid", "id"):
                    guid = value or href
                elif key in ("pubdate", "published", "updated", "date"):
                    pubdate_raw = value

            link = magnet_link or (
                item_link if item_link.lower().startswith("magnet:")
                else enclosure_link or item_link
            )
            if not magnet_link and guid.lower().startswith("magnet:"):
                magnet_link = guid
            if magnet_link:
                link = magnet_link
            # IPT may put the signed download in the link and a details page in the enclosure.
            if is_ipt_download(item_link):
                link = item_link
            item_id = guid or magnet_link or item_link or f"{title}|{pubdate_raw}"
            if not link:
                for child in item.iter():
                    for attr_name, attr_value in child.attrib.items():
                        if attr_name.casefold().endswith("magneturi") and attr_value.strip():
                            link = attr_value.strip()
                            break
                    if link:
                        break
            if not link:
                continue

            info_hash = cls._child_text(item, {"infohash"}).casefold()
            if re.fullmatch(r"[0-9a-f]{40}", info_hash):
                item_id = info_hash
            seeders = cls._child_text(item, {"seeders"})
            parsed.append({
                "id": item_id,
                "title": title,
                "link": link,
                "published_at": cls._parse_datetime(pubdate_raw),
                "published_raw": pubdate_raw,
                "category_id": cls._child_text(item, {"categoryid"}),
                "category": cls._child_text(item, {"category"}),
                "seeders": int(seeders) if seeders.isascii() and seeders.isdecimal() else None,
            })
        return parsed

    async def fetch_iptorrents(self) -> list[dict[str, Any]]:
        url = os.environ.get("IPTORRENTS_RSS_URL", "").strip()
        if not url:
            raise RuntimeError("آدرس RSS خصوصی در فایل .env تنظیم نشده است.")
        try:
            items = await self._fetch_feed_url(url)
        except Exception as exc:
            # HTTP errors can contain the entire feed URL including the passkey.
            raise RuntimeError(f"خواندن RSS خصوصی ناموفق بود ({type(exc).__name__}).") from None
        releases = []
        for item in items:
            if not is_ipt_download(item["link"]):
                continue
            # GUIDs often contain the signed URL. Only store a digest in tracker state.
            digest = hashlib.sha256(item["id"].encode()).hexdigest()
            releases.append({**item, "id": f"ipt:{digest}", "source": "IPTorrents"})
        return releases

    async def _fetch_feed(self, category: str = "Series") -> list[dict[str, Any]]:
        config = self.get_config()
        if category == "Anime":
            feed_url = str(config.get("nyaa_feed_url") or DEFAULT_FEED_URL).strip()
        else:
            feed_url = str(config.get("feed_url") or "https://myrss.org/eztv").strip()
        try:
            return await self._fetch_feed_url(feed_url)
        except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError) as exc:
            fallback = str(config.get("nyaa_fallback_feed_url") or "").strip()
            if category != "Anime" or not fallback or fallback == feed_url:
                raise
            logging.info("Primary Nyaa RSS unavailable (%s); trying %s", exc, fallback)
            return await self._fetch_feed_url(fallback)

    async def _fetch_feed_url(self, feed_url: str) -> list[dict[str, Any]]:
        timeout = aiohttp.ClientTimeout(total=45, connect=20)
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; AdminAutomationRSS/1.0)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        }
        async with aiohttp.ClientSession(
            timeout=timeout,
            headers=headers,
            trust_env=False,
        ) as session:
            async with session.get(feed_url) as response:
                response.raise_for_status()
                body = await response.text(errors="replace")
        return self._parse_feed(body)

    def _show_releases(self, show: dict[str, Any], releases: list[dict[str, Any]], first_episode: int, stats=None):
        matches = []
        source = show.get("torrent_source", "public")
        for release in releases:
            title = release["title"]
            private = release.get("source") == "IPTorrents"
            if private:
                if show["category"] != "Series" or source not in ("private", "both"):
                    continue
                if release.get("seeders") == 0 or not is_ipt_download(release["link"]):
                    continue
            elif source == "private" or is_ipt_download(release["link"]):
                continue
            priority = (0, False, 0)
            if show["category"] == "Anime":
                anime_match = episode_and_metadata(title, show)
                if anime_match is None:
                    continue
                episode, metadata = anime_match
                priority = release_priority(release, metadata, show["dual_audio"])
                if priority is None:
                    continue
            else:
                if not self._matches_show(title, show, exact=private):
                    continue
                if stats is not None:
                    stats["title"] += 1
                parsed = self._release_episode(title)
                if not parsed or parsed[0] != show["season"]:
                    continue
                episode = parsed[1]
                metadata = title
            if episode < first_episode or not DownloaderService.is_torrent_target(release["link"]):
                continue
            if stats is not None:
                stats["eligible"] += 1
            qualities = [quality for quality in show["qualities"] if self._quality_matches(metadata, quality)]
            if qualities:
                if stats is not None:
                    stats["quality"] += 1
                if show["category"] == "Series" and "fullhd_h264" in qualities:
                    seeds = release.get("seeders")
                    priority = (0, seeds is not None, seeds or 0)
                matches.append((priority, release, episode, qualities))

        # Prefer a matching public release to avoid an unnecessary second seed.
        matches.sort(key=lambda match: (match[1].get("source") != "IPTorrents", match[0]), reverse=True)
        return matches

    @classmethod
    def _matches_show(cls, release_title: str, show: dict[str, Any], *, exact: bool = False) -> bool:
        def normalize(value: str) -> str:
            value = value.casefold().replace("'", "").replace("’", "")
            return re.sub(r"[^a-z0-9]+", " ", value).strip()

        if exact:
            # Require the entire name preceding the episode marker in a mixed feed.
            release_title = re.split(r"(?i)(?<![a-z0-9])(?:s\d{1,2}[ ._-]*e\d+|\d{1,2}x\d+)", release_title)[0]
        normalized_title = normalize(release_title)
        candidates = [show["title"], *show.get("aliases", [])]
        for candidate in candidates:
            normalized_candidate = normalize(candidate)
            if exact and normalized_title != normalized_candidate:
                continue
            if normalized_candidate and re.search(
                r"(?<![a-z0-9])" + re.escape(normalized_candidate) + r"(?![a-z0-9])",
                normalized_title,
            ):
                return True
        return False

    @staticmethod
    def _quality_matches(release_title: str, quality: str) -> bool:
        title = str(release_title or "").casefold()
        if quality in ("fullhd_h264", "fullhd_x265"):
            has_fullhd = bool(re.search(r"(?<!\d)(?:1080p|full[ ._-]?hd|fhd)(?![a-z0-9])", title))
            codec = r"(?:h[ ._-]?264|x264|avc)" if quality == "fullhd_h264" else r"\b(?:h[ ._-]?265|x265|hevc)\b"
            return has_fullhd and bool(re.search(codec, title))
        if quality == "480p":
            return bool(re.search(r"(?<!\d)480p(?!\d)", title))
        if quality == "2160p":
            return bool(re.search(r"(?<!\d)2160p(?!\d)", title))
        return False

    def _episode_progress(self, show: dict[str, Any], state: dict[str, Any]) -> int:
        key = self._show_state_key(show)
        progress = state.setdefault("progress", {})
        item = progress.setdefault(key, {})
        try:
            configured_episode = int(show["next_episode"])
        except (TypeError, ValueError):
            configured_episode = 1

        try:
            config_anchor = int(item.get("config_next_episode", configured_episode))
        except (TypeError, ValueError):
            config_anchor = configured_episode
        if config_anchor != configured_episode:
            item["next_episode"] = configured_episode
            item["config_next_episode"] = configured_episode
            item["completed_episodes"] = []

        try:
            current = int(item.get("next_episode", configured_episode))
        except (TypeError, ValueError):
            current = configured_episode
        item.setdefault("config_next_episode", configured_episode)
        return max(1, current)

    def _show_folder_name(self, show: dict[str, Any]) -> str:
        safe_title = re.sub(r'[<>:"/\\|?*]', "", show["title"]).strip().rstrip(". ")
        return safe_title or self._slug(show["title"]) or "Series"

    def _show_folder(self, show: dict[str, Any], episode: int) -> Path:
        return (
            self._workspace()
            / show["category"]
            / self._show_folder_name(show)
            / f"S{show['season']:02d}"
        ).resolve()

    async def _prepare_season(self, show: dict[str, Any], episode: int) -> Path:
        season_dir = self._show_folder(show, episode)
        season_dir.mkdir(parents=True, exist_ok=True)
        await AutomationService.create_season_structure_from_server(
            season_dir,
            category=show["category"],
        )
        return season_dir

    async def _remote_quality_directories(self, season_dir: Path) -> set[str]:
        remote_path = AutomationService.compute_server_remote_dir_for_local_path(season_dir)
        cache_key = remote_path.casefold()
        cached = self._remote_quality_cache.get(cache_key)
        now = time.monotonic()
        if cached and now - cached[0] < 60:
            return set(cached[1])

        try:
            info = await self._inspect_remote_directory(remote_path)
            directories = {
                str(value).casefold()
                for value in (info.get("dirs", []) or [])
                if str(value).strip()
            }
            self._remote_quality_cache[cache_key] = (now, directories)
            return set(directories)
        except Exception:
            logging.exception("Could not inspect remote EZTV season folder %s", remote_path)
            if cached:
                return set(cached[1])
            return set()

    def _quality_folder_candidates(self, show: dict[str, Any], quality: str) -> list[str]:
        configured = show.get("quality_folders", {})
        if isinstance(configured, dict) and configured.get(quality):
            value = configured[quality]
            if isinstance(value, str):
                return [value]
            if isinstance(value, list):
                return [str(item) for item in value if str(item).strip()]

        if quality == "fullhd_h264":
            return ["FullHD"]
        if quality == "fullhd_x265":
            return ["1080p-x265"]
        if quality == "480p":
            return ["480p-RMTeam", "480p-EBTV"]
        if quality == "2160p":
            return ["2160p-HDR-x265"]
        return []

    async def _resolve_quality_folder(
        self,
        show: dict[str, Any],
        season_dir: Path,
        quality: str,
    ) -> Path:
        candidates = self._quality_folder_candidates(show, quality)
        remote_dirs = await self._remote_quality_directories(season_dir)
        local_dirs = {
            child.name.casefold()
            for child in season_dir.iterdir()
            if child.is_dir()
        }
        for name in candidates:
            if name.casefold() in local_dirs or name.casefold() in remote_dirs:
                path = season_dir / name
                path.mkdir(parents=True, exist_ok=True)
                return path

        if candidates:
            path = season_dir / candidates[0]
            path.mkdir(parents=True, exist_ok=True)
            return path
        raise RuntimeError(f"No destination folder configured for quality {quality}")

    @staticmethod
    def _find_episode_files(folder: Path, season: int, episode: int) -> list[Path]:
        if not folder.exists():
            return []
        expected = f"S{season:02d}E{episode:02d}"
        found: list[Path] = []
        for path in folder.rglob("*"):
            if {"_incoming_downloads", "_rejected_downloads"}.intersection(path.relative_to(folder).parts):
                continue
            if not path.is_file() or path.suffix.casefold() not in DownloaderService.VIDEO_EXTENSIONS:
                continue
            tag = AutomationService.extract_episode_tag(path.name, fallback_season=season)
            if tag and tag.upper() == expected:
                found.append(path.resolve())
        return found

    @classmethod
    def _listed_episode_files(cls, names: list[str], season: int, episode: int) -> list[str]:
        expected = f"S{season:02d}E{episode:02d}"
        found: list[str] = []
        for raw_name in names or []:
            name = Path(str(raw_name)).name
            if Path(name).suffix.casefold() not in cls.VIDEO_EXTENSIONS:
                continue
            tag = AutomationService.extract_episode_tag(name, fallback_season=season)
            if tag and tag.upper() == expected:
                found.append(name)
        return found

    async def _inspect_remote_directory(
        self,
        remote_dir: str,
        refresh: bool = False,
    ) -> dict[str, Any]:
        cache_key = str(remote_dir or "").casefold()
        now = time.monotonic()

        cache = getattr(self, "_remote_listing_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._remote_listing_cache = cache

        cached = cache.get(cache_key)
        if not refresh and cached and now - cached[0] < 30:
            return dict(cached[1])
        try:
            info = await CuteFTPService.inspect_remote_dir(remote_dir)
        except Exception as exc:
            logging.warning("Remote EZTV inspection failed for %s: %s", remote_dir, exc)
            info = {
                "exists": False,
                "checked": False,
                "files": [],
                "dirs": [],
                "error": str(exc),
            }
        cache[cache_key] = (now, dict(info))
        return dict(info)

    async def _episode_folder_presence(
        self,
        folder: Path,
        season: int,
        episode: int,
        refresh_remote: bool = False,
    ) -> tuple[list[Path], list[str], dict[str, Any]]:
        local_files = self._find_episode_files(folder, season, episode)
        remote_path = AutomationService.compute_server_remote_dir_for_local_path(folder)
        remote_info = await self._inspect_remote_directory(remote_path, refresh=refresh_remote)
        remote_files = self._listed_episode_files(
            list(remote_info.get("files", []) or []),
            season,
            episode,
        )
        return local_files, remote_files, remote_info

    async def _latest_server_episode(self, show: dict[str, Any]) -> int:
        season = show["season"]
        season_dir = self._show_folder(show, show["next_episode"])
        root = AutomationService.compute_server_remote_dir_for_local_path(season_dir)

        async def listing(path: str) -> dict[str, Any]:
            info = await self._inspect_remote_directory(path, refresh=True)
            if not info.get("checked") or info.get("unavailable_servers") or info.get("error"):
                raise RuntimeError(f"Incomplete FTP listing for {path}")
            return info

        def episodes(info: dict[str, Any]) -> set[int]:
            numbers = set()
            for name in info.get("files", []):
                if Path(name).suffix.casefold() in self.VIDEO_EXTENSIONS:
                    tag = AutomationService.extract_episode_tag(name, fallback_season=season)
                    if tag and tag.startswith(f"S{season:02d}E"):
                        numbers.add(int(tag.split("E")[1]))
            return numbers

        info = await listing(root)
        published = episodes(info)
        folders = {
            quality: {name.casefold() for name in self._quality_folder_candidates(show, quality)}
            for quality in show["qualities"]
        }
        raw = {quality: set() for quality in folders}
        for name in info.get("dirs", []):
            folded = name.casefold()
            output = "softsub" in folded or folded == "hardsub" or folded.endswith("-hardsub")
            qualities = [quality for quality, names in folders.items() if folded in names]
            if output or qualities:
                found = episodes(await listing(f"{root.rstrip('/')}/{name}"))
                if output:
                    published.update(found)
                for quality in qualities:
                    raw[quality].update(found)
        if raw:
            published.update(set.intersection(*raw.values()))
        return max(published, default=0)

    async def _sync_server_progress(self, shows: list[dict[str, Any]], now: datetime) -> None:
        if now.hour < 1:
            return
        today = now.date().isoformat()
        state = self._load_state()
        for show in shows:
            key = self._show_state_key(show)
            if state["progress"].get(key, {}).get("last_server_sync_date") == today:
                continue
            try:
                latest = await self._latest_server_episode(show)
            except Exception as exc:
                logging.warning("Nightly episode check failed for %s: %s", key, exc)
                continue
            # Telegram may edit the show or its progress while FTP requests are in flight.
            if show not in self.get_shows():
                continue
            state = self._load_state()
            current = self._episode_progress(show, state)
            item = state["progress"][key]
            item["next_episode"] = max(current, latest + 1)
            item["last_server_sync_date"] = today
            self._save_state(state)

    @staticmethod
    def _is_quality_folder_name(name: str) -> bool:
        low = str(name or "").casefold()
        if (
            low in {
                "srt", "sub", "softsub", "hardsub",
                "_incoming_downloads", "_rejected_downloads",
            }
            or low.endswith(("-softsub", "-hardsub"))
        ):
            return False
        return bool(
            re.search(r"(?<!\d)(?:2160p|4k|uhd|1080p|fullhd|fhd|720p|480p|360p|240p)(?!\d)", low)
        )

    def _today_episodes_for_show(
        self,
        show: dict[str, Any],
        state: dict[str, Any],
        local_date,
    ) -> list[int]:
        prefix = self._show_state_key(show) + "|"
        scheduled_prefix = f"{show['category']}|{self._slug(show['title'])}|"
        episodes: set[int] = set()

        def is_today(value: Any) -> bool:
            parsed = self._parse_datetime(str(value or ""))
            return bool(parsed and parsed.astimezone(self._timezone()).date() == local_date)

        def collect(key: str, stamps: list[Any]):
            if not str(key).startswith(prefix):
                return
            match = re.search(r"\|S(\d{2})E(\d{2})(?:\||$)", str(key), re.IGNORECASE)
            if not match or int(match.group(1)) != int(show["season"]):
                return
            if any(is_today(stamp) for stamp in stamps):
                episodes.add(int(match.group(2)))

        for key, stamps in state.get("release_history", {}).items():
            collect(key, stamps if isinstance(stamps, list) else [])
        for key, item in state.get("rss_matches", {}).items():
            if isinstance(item, dict):
                collect(key, [
                    item.get("first_seen_at"),
                    item.get("published_at"),
                    item.get("updated_at"),
                ])
        for key, item in state.get("scheduled_tasks", {}).items():
            if not isinstance(item, dict) or not str(key).startswith(scheduled_prefix):
                continue
            match = re.search(r"\|S(\d{2})E(\d{2})(?:\||$)", str(key), re.IGNORECASE)
            if not match or int(match.group(1)) != int(show["season"]):
                continue

            if any(is_today(stamp) for stamp in (item.get("queued_at"), item.get("finished_at"))):
                episodes.add(int(match.group(2)))
                continue

            task = queue_engine.tasks.get(str(item.get("task_id") or ""))
            finished_ts = float(getattr(task, "finished_ts", 0) or 0) if task else 0.0
            if finished_ts > 0:
                finished_at = datetime.fromtimestamp(finished_ts, tz=timezone.utc)
                if finished_at.astimezone(self._timezone()).date() == local_date:
                    episodes.add(int(match.group(2)))

        return sorted(episodes)

    def _release_history_key(self, show: dict[str, Any], episode: int) -> str:
        return f"{self._show_state_key(show)}|{self._episode_tag(show['season'], episode)}"

    def _record_release_time(
        self,
        state: dict[str, Any],
        show: dict[str, Any],
        episode: int,
        published_at: datetime | None,
    ) -> None:
        if not published_at:
            return
        history = state.setdefault("release_history", {})
        key = self._release_history_key(show, episode)
        values = history.setdefault(key, [])
        stamp = published_at.astimezone(timezone.utc).isoformat()
        if stamp not in values:
            values.append(stamp)
        history[key] = values[-self.MAX_HISTORY_PER_EPISODE:]

    @staticmethod
    def _scheduled_key(show: dict[str, Any], episode: int, quality: str) -> str:
        return f"{show['category']}|{EZTVTrackerService._slug(show['title'])}|S{show['season']:02d}E{episode:02d}|{quality}"

    def _task_is_active(self, task_id: str) -> bool:
        task = queue_engine.tasks.get(str(task_id))
        return bool(task and not task.is_finished and not task.is_cancelled)

    def manual_release_key(self, filename: str, destination: Path) -> str:
        parsed = self._release_episode(filename)
        if not parsed:
            return ""
        season, episode = parsed
        destination = destination.resolve()
        matches = set()
        for show in self.get_shows():
            if show["category"] != "Series" or show["season"] != season:
                continue
            season_dir = self._show_folder(show, episode)
            in_season = destination.is_relative_to(season_dir)
            if not in_season and not self._matches_show(filename, show):
                continue
            folder_names = set()
            if in_season:
                folder_names.update(part.casefold() for part in destination.relative_to(season_dir).parts)
            for quality in show["qualities"]:
                folders = self._quality_folder_candidates(show, quality)
                if any(name.casefold() in folder_names for name in folders) or self._quality_matches(filename, quality):
                    matches.add(self._scheduled_key(show, episode, quality))
        return matches.pop() if len(matches) == 1 else ""

    def _manual_marker(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.state_file.parent / "manual_eztv" / digest

    def record_manual_video(self, video: Path) -> None:
        key = self.manual_release_key(video.name, video.parent)
        if key:
            marker = self._manual_marker(key)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()

    async def _download_release_job(
        self,
        bot,
        chat_id: int,
        release_link: str,
        destination: Path,
        expected_episode_tag: str,
        anime_show: dict[str, Any] | None = None,
        progress_callback=None,
        *, private_torrent: bool = False,
    ):
        from bot.download_handlers import _smart_download_pipeline_job
        return await _smart_download_pipeline_job(
            bot,
            chat_id,
            release_link,
            destination,
            progress_callback=progress_callback,
            automated_background=True,
            expected_episode_tag=expected_episode_tag,
            anime_show=anime_show,
            private_torrent=private_torrent,
        )

    async def _queue_release(
        self,
        bot,
        show: dict[str, Any],
        episode: int,
        quality: str,
        release: dict[str, Any],
        destination: Path,
        state: dict[str, Any],
    ) -> str | None:
        key = self._scheduled_key(show, episode, quality)
        scheduled = state.setdefault("scheduled_tasks", {})
        previous = scheduled.get(key, {})
        anime_show = show if show["category"] == "Anime" else None
        audio_mode = show["dual_audio"] if anime_show else None
        previous_id = str(previous.get("task_id", "")) if isinstance(previous, dict) else str(previous)
        if previous_id and self._task_is_active(previous_id):
            return None
        same_mode = isinstance(previous, dict) and previous.get("dual_audio") == audio_mode
        rejected_ids = previous.get("audio_rejected_release_ids", []) if same_mode else []
        if release["id"] in rejected_ids:
            return None
        if same_mode and previous.get("result") != "audio_mismatch" and previous.get("queued_at"):
            try:
                previous_queued_at = self._parse_datetime(str(previous["queued_at"]))
                if previous_queued_at and (
                    datetime.now(timezone.utc) - previous_queued_at
                ).total_seconds() < 900:
                    return None
            except Exception:
                pass

        local_existing, remote_existing, _ = await self._episode_folder_presence(
            destination, show["season"], episode
        )
        if local_existing or remote_existing:
            scheduled.pop(key, None)
            return None

        admin_ids = cfg.get("telegram", "admin_ids", []) or []
        if not admin_ids:
            logging.warning("EZTV tracker found a release but no Telegram admin_ids are configured.")
            return None
        chat_id = int(admin_ids[0])

        if show["category"] == "Series":
            manual_pending = any(
                task.manual_eztv_key == key and self._task_is_active(task.task_id)
                for task in queue_engine.tasks.values()
            )
            if manual_pending or self._manual_marker(key).exists():
                logging.info("Skipped EZTV release covered by a manual download: %s", key)
                return None

        source = "Nyaa" if anime_show else release.get("source", "EZTV")
        queue_task = await queue_engine.add_task(
            "download",
            f"{source} [{show['title']} {self._episode_tag(show['season'], episode)} {quality}]",
            self._download_release_job,
            bot,
            chat_id,
            release["link"],
            destination,
            self._episode_tag(show["season"], episode),
            anime_show,
            private_torrent=source == "IPTorrents",
            notify_completion=False,
            download_name=str(release.get("title") or ""),
        )
        try:
            from services.daily_activity_service import DailyActivityService
            DailyActivityService.record(
                "eztv_release_queued",
                media_title=show["title"],
                folder_title=self._show_folder_name(show),
                category=show["category"],
                episode=self._episode_tag(show["season"], episode),
                quality=quality,
                source=source,
                task_id=queue_task.task_id,
                release_title=release.get("title", ""),
            )
        except Exception:
            logging.exception("Could not record EZTV release queue event")
        scheduled[key] = {
            "task_id": queue_task.task_id,
            "release_id": release["id"],
            "show_title": show["title"],
            "episode_tag": self._episode_tag(show["season"], episode),
            "quality": quality,
            "queued_at": datetime.now(timezone.utc).isoformat(),
            "reported": False,
            "dual_audio": audio_mode,
            "audio_rejected_release_ids": rejected_ids,
        }
        return queue_task.task_id

    def _collect_finished_task_updates(self, state: dict[str, Any]) -> list[dict[str, str]]:
        """Collect terminal download statuses once; one poll produces at most one admin summary."""
        updates: list[dict[str, str]] = []
        scheduled = state.setdefault("scheduled_tasks", {})
        now = datetime.now(timezone.utc).isoformat()

        for key, item in list(scheduled.items()):
            if not isinstance(item, dict):
                continue
            if item.get("reported"):
                continue
            task_id = str(item.get("task_id", "")).strip()
            if not task_id:
                continue
            task = queue_engine.tasks.get(task_id)
            if not task or not task.is_finished:
                continue

            status = str(task.status or "")
            is_success = "تکمیل" in status or status.startswith("✅")
            show = str(item.get("show_title") or (key.split("|")[1] if "|" in key else "سریال"))
            episode_match = re.search(r"(S\d{2}E\d{2})", key, flags=re.IGNORECASE)
            episode_tag = str(item.get("episode_tag") or (
                episode_match.group(1).upper() if episode_match else "قسمت"
            ))
            quality = str(item.get("quality") or key.rsplit("|", 1)[-1])

            item["reported"] = True
            item["finished_at"] = now
            item["result"] = "success" if is_success else "failed"
            if not is_success and str(task.error or "").startswith(AUDIO_MISMATCH):
                item["result"] = "audio_mismatch"
                rejected_ids = item.setdefault("audio_rejected_release_ids", [])
                rejected_ids.append(item["release_id"])
                item["audio_rejected_release_ids"] = rejected_ids[-self.MAX_HISTORY_PER_EPISODE:]
            item["final_status"] = status
            if not is_success:
                item["queued_at"] = now

            updates.append({
                "show": show,
                "episode": episode_tag,
                "quality": quality,
                "task_id": task_id,
                "result": "success" if is_success else "failed",
                "detail": str(task.error or task.progress or status)[:180],
                "file_name": download_display_name(task)[:160],
            })

        return updates

    async def _series_index_report_lines(self, shows: list[dict[str, Any]]) -> list[str]:
        targets = {
            (show["category"], self._show_folder_name(show))
            for show in shows if show.get("category") in ("Series", "Anime")
        }
        return await series_index_lines(targets, limit=30)

    async def poll_once(self, bot, send_summary: bool = True, *, force_uindex: bool = False) -> dict[str, Any]:
        async with self._poll_lock:
            shows = self.get_shows()
            if not shows and not force_uindex:
                return {"shows": 0, "queued": [], "message": "فهرست عناوین RSS هنوز تنظیم نشده است."}

            await self._sync_server_progress(shows, datetime.now(self._timezone()))
            shows = self.get_shows()
            categories = list(dict.fromkeys(
                show["category"] for show in shows if show.get("torrent_source") != "private"
            ))
            requests = [self._fetch_feed(category) for category in categories]
            if any(show.get("torrent_source") in ("private", "both") for show in shows):
                categories.append("IPTorrents")
                requests.append(self.fetch_iptorrents())
            if force_uindex or "Series" in categories:
                categories.append("UIndex")
                requests.append(self.uindex.fetch(
                    lambda message: self._send_admin_message(bot, message), force=force_uindex
                ))
            feed_results = await asyncio.gather(
                *requests,
                return_exceptions=True,
            )
            releases_by_category = {}
            feed_errors = {}
            uindex_count = None
            for category, result in zip(categories, feed_results):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, Exception):
                    source = "Nyaa" if category == "Anime" else "EZTV" if category == "Series" else category
                    logging.warning("%s RSS poll failed: %s", source, result)
                    feed_errors[source] = str(result)
                else:
                    if category == "UIndex":
                        uindex_count = len(result)
                    group = "Series" if category in ("UIndex", "IPTorrents") else category
                    releases_by_category.setdefault(group, []).extend(result)
            uindex_status = {"uindex_count": uindex_count, "uindex_pending": self.uindex.pending}
            if not shows:
                return {"shows": 0, "queued": [], "feed_errors": feed_errors, **uindex_status}
            state = self._load_state()
            seen_ids = set(str(x) for x in state.get("seen_item_ids", []))
            added_ids: list[str] = []
            completed_updates = self._collect_finished_task_updates(state)
            queued: list[dict[str, str]] = []
            already_local: list[str] = []
            already_remote: list[str] = []
            series_stats = dict(title=0, eligible=0, quality=0, skipped_queue=0)
            current_time = datetime.now(timezone.utc)

            for show in shows:
                if show["category"] not in releases_by_category:
                    continue
                first_expected_episode = self._episode_progress(show, state)
                season_dir = self._show_folder(show, first_expected_episode)
                season_prepared = False
                candidate_episodes: set[int] = {first_expected_episode}

                # Process every matching RSS release at/after the configured episode.
                # Release weekdays are informational only: releases can appear on several
                # days, and several episode entries can appear in a single poll.
                for _, release, release_episode, matching_qualities in self._show_releases(
                    show, releases_by_category[show["category"]], first_expected_episode,
                    series_stats if show["category"] == "Series" else None,
                ):
                    release_id = str(release["id"])
                    release_tag = self._episode_tag(show["season"], release_episode)

                    if not season_prepared:
                        season_dir = await self._prepare_season(show, release_episode)
                        season_prepared = True
                    candidate_episodes.add(release_episode)

                    self._record_release_time(
                        state, show, release_episode, release.get("published_at")
                    )
                    rss_matches = state.setdefault("rss_matches", {})
                    episode_history_key = self._release_history_key(show, release_episode)
                    rss_matches.setdefault(episode_history_key, {
                        "first_seen_at": current_time.isoformat(),
                        "published_at": (
                            release.get("published_at").isoformat()
                            if release.get("published_at") else ""
                        ),
                        "release_id": release_id,
                        "release_title": release["title"],
                    })
                    for quality in matching_qualities:
                        destination = await self._resolve_quality_folder(
                            show, season_dir, quality
                        )
                        local_files, remote_files, _ = await self._episode_folder_presence(
                            destination, show["season"], release_episode
                        )
                        if local_files or remote_files:
                            location = (
                                "Workspace و سرور مقصد"
                                if local_files and remote_files
                                else "Workspace"
                                if local_files
                                else "سرور مقصد"
                            )
                            note = f"{show['title']} {release_tag} {quality}: موجود ({location})"
                            if local_files:
                                already_local.append(note)
                            if remote_files:
                                already_remote.append(note)
                            continue

                        task_id = await self._queue_release(
                            bot,
                            show,
                            release_episode,
                            quality,
                            release,
                            destination,
                            state,
                        )
                        if task_id:
                            queued.append({
                                "show": show["title"],
                                "episode": release_tag,
                                "quality": quality,
                                "task_id": task_id,
                                "release_title": release["title"],
                            })
                        elif show["category"] == "Series":
                            series_stats["skipped_queue"] += 1
                    if release_id not in seen_ids:
                        seen_ids.add(release_id)
                        added_ids.append(release_id)

                progress_item = state.setdefault("progress", {}).setdefault(
                    self._show_state_key(show), {}
                )
                completed_episodes = {
                    int(value)
                    for value in progress_item.get("completed_episodes", [])
                    if str(value).isdigit()
                }
                for candidate_episode in sorted(candidate_episodes):
                    episode_status = await self._episode_status(
                        show, candidate_episode, season_dir
                    )
                    if episode_status["complete"]:
                        completed_episodes.add(candidate_episode)
                        for quality in show["qualities"]:
                            state.setdefault("scheduled_tasks", {}).pop(
                                self._scheduled_key(show, candidate_episode, quality), None
                            )
                    else:
                        completed_episodes.discard(candidate_episode)

                next_episode = first_expected_episode
                while next_episode in completed_episodes:
                    next_episode += 1
                progress_item["completed_episodes"] = sorted(completed_episodes)[-250:]
                progress_item["next_episode"] = next_episode

            state["seen_item_ids"] = list(seen_ids)[-self.MAX_SEEN_IDS:]
            if releases_by_category:
                state["last_feed_check"] = current_time.isoformat()
            self._save_state(state)

            if send_summary and (
                queued or completed_updates or ((already_local or already_remote) and added_ids)
            ):
                lines = ["📡 <b>گزارش خودکار RSS</b>"]
                if queued:
                    lines.append(f"✅ {len(queued)} دانلود جدید به صف اضافه شد:")
                    for item in queued[:self.MAX_STATUS_ITEMS]:
                        lines.append(
                            f"• {html.escape(item['show'])} "
                            f"<code>{item['episode']}</code> — {html.escape(item['quality'])} "
                            f"(<code>{html.escape(item['task_id'])}</code>)\n"
                            f"  📄 <code>{html.escape(item['release_title'][:160])}</code>"
                        )
                if already_local and added_ids:
                    lines.append(
                        f"✅ {len(already_local)} مورد از انتشارهای جدید از قبل در Workspace موجود بودند."
                    )
                if already_remote and added_ids:
                    lines.append(
                        f"☁️ {len(already_remote)} مورد از انتشارهای جدید از قبل روی سرور مقصد موجود بودند."
                    )

                if completed_updates:
                    success_items = [item for item in completed_updates if item["result"] == "success"]
                    failed_items = [item for item in completed_updates if item["result"] != "success"]
                    if success_items:
                        lines.append(f"\n✅ دانلودهای تکمیل‌شده: {len(success_items)}")
                        for item in success_items[:self.MAX_STATUS_ITEMS]:
                            lines.append(
                                f"• {html.escape(item['show'])} "
                                f"<code>{html.escape(item['episode'])}</code> — "
                                f"{html.escape(item['quality'])}: <code>{html.escape(item['file_name'])}</code>"
                            )
                    if failed_items:
                        lines.append(f"\n❌ دانلودهای ناموفق: {len(failed_items)}")
                        for item in failed_items[:self.MAX_STATUS_ITEMS]:
                            lines.append(
                                f"• {html.escape(item['show'])} "
                                f"<code>{html.escape(item['episode'])}</code> — "
                                f"{html.escape(item['quality'])}: <code>{html.escape(item['file_name'])}</code>\n"
                                f"  {html.escape(item['detail'])}"
                            )
                if not queued and not completed_updates and not already_local and not already_remote:
                    lines.append("در این نوبت انتشار منطبق با قسمت‌های مورد انتظار پیدا نشد.")
                active_titles = {
                    str(item.get("show") or "").strip()
                    for item in (queued + completed_updates)
                    if str(item.get("show") or "").strip()
                }
                if already_local or already_remote:
                    active_titles.update(
                        str(show.get("title") or "").strip()
                        for show in shows
                        if any(
                            note.startswith(f"{str(show.get('title') or '').strip()} ")
                            for note in (already_local + already_remote)
                        )
                    )
                active_shows = [
                    show for show in shows
                    if str(show.get("title") or "").strip() in active_titles
                ]
                lines.extend(await self._series_index_report_lines(active_shows))
                await self._send_admin_message(bot, "\n".join(lines))
            return {
                **uindex_status,
                "shows": len(shows),
                "queued": queued,
                "completed_updates": completed_updates,
                "already_local": already_local,
                "already_remote": already_remote,
                "release_count": sum(map(len, releases_by_category.values())),
                "feed_counts": {category: len(items) for category, items in releases_by_category.items()},
                "series_stats": series_stats,
                "feed_errors": feed_errors,
            }

    def _expected_release_time(
        self,
        state: dict[str, Any],
        show: dict[str, Any],
        episode: int,
    ) -> str | None:
        history = state.get("release_history", {}).get(
            self._release_history_key(show, episode), []
        )
        times: list[int] = []
        for raw in history[-8:]:
            parsed = self._parse_datetime(raw)
            if parsed:
                local = parsed.astimezone(self._timezone())
                times.append(local.hour * 60 + local.minute)
        if not times:
            previous_key = self._release_history_key(show, max(1, episode - 1))
            previous = state.get("release_history", {}).get(previous_key, [])
            for raw in previous[-8:]:
                parsed = self._parse_datetime(raw)
                if parsed:
                    local = parsed.astimezone(self._timezone())
                    times.append(local.hour * 60 + local.minute)
        if not times:
            return None
        minutes = int(statistics.median(times)) % (24 * 60)
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    async def _episode_status(
        self,
        show: dict[str, Any],
        episode: int,
        season_dir: Path | None = None,
    ) -> dict[str, Any]:
        season_dir = season_dir or self._show_folder(show, episode)

        remote_root = AutomationService.compute_server_remote_dir_for_local_path(season_dir)
        remote_root_info = await self._inspect_remote_directory(remote_root)
        remote_name_map = {
            str(name).casefold(): str(name)
            for name in (remote_root_info.get("dirs", []) or [])
            if str(name).strip()
        }
        local_name_map = {
            child.name.casefold(): child.name
            for child in season_dir.iterdir()
            if child.is_dir()
        } if season_dir.is_dir() else {}

        # Show only configured alternatives that physically exist locally/on the server.
        # If none exists yet, keep one canonical expected folder instead of listing every
        # mutually exclusive option (e.g. both 480p-RMTeam and 480p-EBTV).
        actual_name_map = {**remote_name_map, **local_name_map}
        configured_candidates: dict[str, list[str]] = {}
        candidate_names: dict[str, str] = {}
        for quality in show["qualities"]:
            names = self._quality_folder_candidates(show, quality)
            existing_names = [
                actual_name_map[name.casefold()]
                for name in names
                if name.casefold() in actual_name_map
            ]
            selected_names = existing_names or names[:1]
            configured_candidates[quality] = selected_names
            for name in selected_names:
                candidate_names.setdefault(name.casefold(), name)

        for folded, name in actual_name_map.items():
            if self._is_quality_folder_name(name):
                candidate_names.setdefault(folded, name)

        quality_folders: dict[str, dict[str, Any]] = {}
        for folded, name in sorted(candidate_names.items(), key=lambda item: item[1].casefold()):
            local_name = local_name_map.get(folded, name)
            local_dir = season_dir / local_name
            local_files = (
                self._find_episode_files(local_dir, show["season"], episode)
                if local_dir.is_dir()
                else []
            )
            remote_actual_name = remote_name_map.get(folded)
            remote_files: list[str] = []
            if remote_actual_name:
                remote_path = f"{remote_root.rstrip('/')}/{remote_actual_name}"
                remote_info = await self._inspect_remote_directory(remote_path)
                remote_files = self._listed_episode_files(
                    list(remote_info.get("files", []) or []),
                    show["season"],
                    episode,
                )

            quality_folders[name] = {
                "local": bool(local_files),
                "remote": bool(remote_files),
                "present": bool(local_files or remote_files),
                "local_files": [item.name for item in local_files],
                "remote_files": remote_files,
            }

        quality_by_folded = {
            name.casefold(): detail
            for name, detail in quality_folders.items()
        }
        configured_presence = {
            quality: any(
                quality_by_folded.get(name.casefold(), {}).get("present", False)
                for name in names
            )
            for quality, names in configured_candidates.items()
        }

        # The season's folders identify expected outputs even before this episode is encoded.
        hard_folders = {
            key for key in actual_name_map if key == "hardsub" or key.endswith("-hardsub")
        }
        output_names = {
            key: name for key, name in actual_name_map.items()
            if "softsub" in key or key in hard_folders
        }
        soft_local = False
        soft_remote = False
        hard_local = False
        hard_remote = False

        for folded, name in output_names.items():
            local_name = local_name_map.get(folded, name)
            local_dir = season_dir / local_name
            local_files = (
                self._find_episode_files(local_dir, show["season"], episode)
                if local_dir.is_dir()
                else []
            )
            remote_files: list[str] = []
            remote_actual_name = remote_name_map.get(folded)
            if remote_actual_name:
                remote_path = f"{remote_root.rstrip('/')}/{remote_actual_name}"
                remote_info = await self._inspect_remote_directory(remote_path)
                remote_files = self._listed_episode_files(
                    list(remote_info.get("files", []) or []),
                    show["season"],
                    episode,
                )

            if "softsub" in folded:
                soft_local = soft_local or bool(local_files)
                soft_remote = soft_remote or bool(remote_files)
            if folded in hard_folders:
                hard_local = hard_local or bool(local_files)
                hard_remote = hard_remote or bool(remote_files)

        soft_present = soft_local or soft_remote
        hard_present = hard_local or hard_remote
        required_outputs = self.get_config().get("required_outputs", ["softsub", "hardsub"])
        if not isinstance(required_outputs, list):
            required_outputs = ["softsub", "hardsub"]
        # A failed listing cannot rule out a HardSub folder on another server.
        remote_checked = bool(remote_root_info.get("checked", False))
        remote_unavailable = list(remote_root_info.get("unavailable_servers", []) or [])
        if not hard_folders and remote_checked and not remote_unavailable:
            required_outputs = [
                item for item in required_outputs if str(item).casefold() != "hardsub"
            ]

        all_raw = bool(configured_presence) and all(configured_presence.values())
        any_raw = any(detail["present"] for detail in quality_folders.values())
        missing_qualities = [
            quality for quality, present in configured_presence.items() if not present
        ]

        outputs_ok = all(
            (soft_present if str(item).casefold() == "softsub"
             else hard_present if str(item).casefold() == "hardsub"
             else True)
            for item in required_outputs
        )

        return {
            "raw_present": {
                name: bool(detail["present"])
                for name, detail in quality_folders.items()
            },
            "quality_folders": quality_folders,
            "configured_presence": configured_presence,
            "any_raw": any_raw,
            "all_raw": all_raw,
            "missing_qualities": missing_qualities,
            "softsub": soft_present,
            "softsub_local": soft_local,
            "softsub_remote": soft_remote,
            "hardsub": hard_present,
            "hardsub_local": hard_local,
            "hardsub_remote": hard_remote,
            "remote_checked": remote_checked,
            "remote_unavailable": remote_unavailable,
            "required_outputs": required_outputs,
            "complete": all_raw and outputs_ok,
        }

    async def build_daily_report(self) -> str:
        shows = self.get_shows()
        if not shows:
            return "📊 <b>گزارش روزانه EZTV</b>\nلیست سریال‌ها در <code>config.yaml</code> خالی است."

        state = self._load_state()
        local_now = datetime.now(self._timezone())
        today = local_now.date()
        lines = [
            f"📊 <b>گزارش روزانه EZTV — {local_now.strftime('%Y-%m-%d')}</b>",
            "",
        ]

        activity_count = 0
        active_shows: list[dict[str, Any]] = []
        for show in shows:
            today_episodes = self._today_episodes_for_show(show, state, today)
            if not today_episodes:
                continue

            active_shows.append(show)
            for episode in today_episodes:
                activity_count += 1
                tag = self._episode_tag(show["season"], episode)
                season_dir = self._show_folder(show, episode)
                status = await self._episode_status(show, episode, season_dir)

                scheduled_keys = [
                    self._scheduled_key(show, episode, quality)
                    for quality in show["qualities"]
                ]
                active_downloads = []
                for key in scheduled_keys:
                    scheduled = state.get("scheduled_tasks", {}).get(key)
                    if isinstance(scheduled, dict):
                        task_id = str(scheduled.get("task_id", ""))
                        if self._task_is_active(task_id):
                            active_downloads.append(queue_engine.tasks[task_id])
                release_key = self._release_history_key(show, episode)
                release_history = state.get("release_history", {}).get(release_key, [])
                rss_match = state.get("rss_matches", {}).get(release_key, {})
                published_in_feed = bool(release_history or rss_match)

                if not status["any_raw"] and active_downloads:
                    headline = "📥 منتشر شده و دانلود در صف/در حال اجرا"
                elif not status["any_raw"] and published_in_feed:
                    headline = "⚠️ در RSS دیده شده، اما هنوز فایل در دسترس نیست"
                elif not status["any_raw"]:
                    headline = "⏳ فعالیت امروز ثبت شده، اما فایل کیفیتی پیدا نشد"
                elif status["complete"]:
                    headline = "✅ همه کیفیت‌های تنظیم‌شده و خروجی‌های لازم موجودند"
                else:
                    headline = "🟠 بخشی از فایل‌ها یا پردازش‌ها موجود است"

                lines.append(
                    f"🎬 <b>{html.escape(show['title'])}</b> — "
                    f"<code>{tag}</code>"
                )
                lines.append(headline)
                if status["missing_qualities"]:
                    missing = "، ".join(html.escape(q) for q in status["missing_qualities"])
                    lines.append("کیفیت‌های باقی‌مانده: " + missing)
                outputs = []
                required = {str(name).casefold() for name in status["required_outputs"]}
                for key, label in (("softsub", "سافت‌ساب"), ("hardsub", "هاردساب")):
                    if key in required:
                        ready = status[f"{key}_local"] or status[f"{key}_remote"]
                        outputs.append(("✅ " if ready else "⏳ ") + label)
                if outputs:
                    lines.append("  ·  ".join(outputs))

                if not status["remote_checked"]:
                    lines.append("⚠️ بررسی سرور مقصد کامل نشد؛ وضعیت محلی جداگانه نمایش داده شده است.")
                elif status["remote_unavailable"]:
                    unavailable = "، ".join(
                        html.escape(str(item.get("name") or item.get("id") or "سرور"))
                        for item in status["remote_unavailable"]
                    )
                    lines.append(f"⚠️ دسترسی به برخی سرورها برقرار نشد: {unavailable}")

                expected_time = self._expected_release_time(state, show, episode)
                if not published_in_feed and expected_time:
                    lines.append(f"⏰ زمان معمول انتشار بر اساس سابقه: حدود <code>{expected_time}</code>")
                lines.append("")

        if activity_count == 0:
            lines.append("امروز هیچ انتشار، دانلود صف‌شده یا پایان دانلودی برای سریال‌های ردیابی‌شده ثبت نشده است.")
        else:
            lines.extend(await self._series_index_report_lines(active_shows))
        return "\n".join(lines)

    async def _send_admin_message(self, bot, text: str) -> None:
        admin_ids = cfg.get("telegram", "admin_ids", []) or []
        chunks: list[str] = []
        current = ""
        for line in text.splitlines():
            candidate = current + ("\n" if current else "") + line
            if len(candidate) > 3800 and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)

        for admin_id in admin_ids:
            for index, chunk in enumerate(chunks):
                try:
                    await bot.send_message(
                        chat_id=int(admin_id),
                        text=chunk,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                except Exception:
                    logging.exception("Could not send EZTV tracker message to admin %s", admin_id)
                if index < len(chunks) - 1:
                    await asyncio.sleep(1.1)

    async def send_daily_report(self, bot) -> str:
        report = await self.build_daily_report()
        await self._send_admin_message(bot, report)
        return report

    async def _loop(self, bot) -> None:
        self._running = True
        logging.info("EZTV RSS tracker loop started.")
        while self._running:
            local_now = datetime.now(self._timezone())
            next_sync = local_now.replace(hour=1, minute=0, second=0, microsecond=0)
            if next_sync <= local_now:
                next_sync += timedelta(days=1)
            try:
                config = self.get_config()
                if bool(config.get("enabled", True)):
                    try:
                        result = await self.poll_once(bot, send_summary=True)
                        errors = result.get("feed_errors", {})
                    except Exception as exc:
                        logging.exception("RSS poll failed")
                        errors = {"RSS": str(exc)}
                    now = time.time()
                    if errors and now - self._last_error_notice >= 1800:
                        self._last_error_notice = now
                        await self._send_admin_message(
                            bot,
                            "⚠️ <b>خطا در بررسی RSS</b>\n" + "\n".join(
                                f"{source}: {html.escape(detail[:700])}"
                                for source, detail in errors.items()
                            ),
                        )

                    local_now = datetime.now(self._timezone())
                    report_time = str(config.get("daily_report_time", "09:00"))
                    try:
                        hour, minute = [int(x) for x in report_time.split(":", 1)]
                    except (TypeError, ValueError):
                        hour, minute = 9, 0
                    state = self._load_state()
                    today = local_now.date().isoformat()
                    if (
                        local_now.hour * 60 + local_now.minute >= hour * 60 + minute
                        and state.get("last_daily_report_date") != today
                    ):
                        await self.send_daily_report(bot)
                        state = self._load_state()
                        state["last_daily_report_date"] = today
                        self._save_state(state)
            except asyncio.CancelledError:
                break
            except Exception:
                logging.exception("Unexpected EZTV tracker loop error")

            try:
                interval = int(self.get_config().get("poll_interval_seconds", 300) or 300)
            except (TypeError, ValueError):
                interval = 300
            interval = max(60, min(interval, 24 * 60 * 60))
            interval = min(interval, max(0, next_sync.timestamp() - time.time()))
            if self.uindex.next_check and any(
                show["category"] == "Series" and show["torrent_source"] != "private" for show in self.get_shows()
            ) and config.get("enabled", True):
                interval = min(interval, max(1, self.uindex.next_check - time.monotonic()))
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
        logging.info("EZTV RSS tracker loop stopped.")

    def start(self, bot) -> None:
        self._running = True
        self.ipt_watch.start(bot, self.fetch_iptorrents)
        if self._task is not None and not self._task.done():
            logging.info("EZTV tracker already running; duplicate start ignored.")
            return
        self._task = asyncio.create_task(self._loop(bot), name="eztv-rss-tracker")

    async def stop(self) -> None:
        self._running = False
        await self.ipt_watch.stop()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        async with self._poll_lock:
            await self.uindex.close()
        self._task = None


eztv_tracker_service = EZTVTrackerService()
