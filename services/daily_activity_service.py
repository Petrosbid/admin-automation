import html
import json
import logging
import re
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.config_loader import cfg


async def series_index_lines(targets: set[tuple[str, str]], limit: int) -> list[str]:
    from services.cuteftp_service import CuteFTPService

    lines = []
    for category in sorted({category for category, _ in targets}):
        try:
            listings = await CuteFTPService.inspect_remote_dir_all(f"/English/{category}")
        except Exception:
            logging.exception("Could not inspect index folders for %s", category)
            continue
        urls_by_title: dict[str, str] = {}
        wanted = {title for group, title in targets if group == category}
        for listing in listings:
            base = listing.get("public_url")
            if not listing.get("exists") or not base:
                continue
            for title in wanted.intersection(listing.get("dirs") or []):
                urls_by_title.setdefault(title, base.rstrip("/") + "/" + quote(title, safe="") + "/")
        for title, url in sorted(urls_by_title.items(), key=lambda pair: pair[0].casefold()):
            lines.append(f'• <a href="{html.escape(url, quote=True)}">{html.escape(title)}</a>')
            if len(lines) == limit:
                break
        if len(lines) == limit:
            break
    return ["", "🔗 <b>ایندکس سریال‌ها و انیمه‌ها</b>", *lines] if lines else []


class DailyActivityService:
    """Persistent daily event journal for download, automation, queue and monitor operations."""

    _lock = threading.Lock()
    _episode_re = re.compile(r"(?i)S(\d{1,2})[ ._-]*E(\d{1,3})")

    @classmethod
    def timezone(cls):
        name = str(cfg.get("eztv_tracker", "timezone", "Asia/Tehran") or "Asia/Tehran")
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return datetime.now().astimezone().tzinfo

    @classmethod
    def _state_dir(cls) -> Path:
        root = cfg.data_dir / "_state"
        root.mkdir(parents=True, exist_ok=True)
        return root

    @classmethod
    def _day_file(cls, day: str) -> Path:
        return cls._state_dir() / f"daily_activity_{day}.jsonl"

    @staticmethod
    def _safe(value: Any):
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, (list, tuple, set)):
            return [DailyActivityService._safe(item) for item in value]
        if isinstance(value, dict):
            return {str(key): DailyActivityService._safe(item) for key, item in value.items()}
        return str(value)

    @classmethod
    def record(cls, event: str, **details) -> None:
        try:
            now = datetime.now(timezone.utc)
            local_now = now.astimezone(cls.timezone())
            payload = {
                "timestamp": now.isoformat(),
                "local_time": local_now.strftime("%H:%M:%S"),
                "date": local_now.date().isoformat(),
                "event": str(event),
                **{key: cls._safe(value) for key, value in details.items()},
            }
            path = cls._day_file(payload["date"])
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            with cls._lock:
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
        except Exception:
            logging.exception("Could not write daily activity event %s", event)

    @classmethod
    def record_media_file(
        cls,
        event: str,
        media_path: Path,
        *,
        source: str = "",
        quality_folder: str = "",
        mode: str = "",
    ) -> None:
        path = Path(media_path).resolve()
        parts = list(path.parts)
        season_index = next(
            (i for i, part in enumerate(parts)
             if re.fullmatch(r"(?i)S(?:eason[ ._-]*)?\d{1,2}", part)),
            None,
        )
        category = "Movies"
        title = path.parent.name
        season = ""
        if season_index is not None:
            season = parts[season_index]
            title = parts[season_index - 1] if season_index > 0 else path.parent.name
            if season_index >= 2 and parts[season_index - 2].casefold() in ("series", "anime"):
                category = parts[season_index - 2]
        else:
            for root_name in ("Movies", "Series", "Anime"):
                if root_name in parts:
                    root_index = parts.index(root_name)
                    if root_index + 1 < len(parts):
                        title = parts[root_index + 1]
                        category = root_name
                    break

        episode_match = cls._episode_re.search(path.name)
        episode = ""
        if episode_match:
            episode = f"S{int(episode_match.group(1)):02d}E{int(episode_match.group(2)):02d}"
        cls.record(
            event,
            category=category,
            media_title=title,
            season=season,
            episode=episode,
            quality_folder=quality_folder or path.parent.name,
            file_name=path.name,
            path=str(path),
            source=source,
            mode=mode,
        )

    @classmethod
    def _read_day(cls, day: str) -> list[dict[str, Any]]:
        path = cls._day_file(day)
        if not path.is_file():
            return []
        events: list[dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(item, dict):
                        events.append(item)
        except OSError:
            logging.exception("Could not read daily activity file %s", path)
        return events

    @staticmethod
    async def _remaining_movie_folders(root: Path | None) -> tuple[list[str], bool]:
        from services.automation_service import AutomationService
        from services.eztv_tracker_service import eztv_tracker_service as tracker

        if root is None:
            return [], False
        remote = AutomationService.compute_server_remote_dir_for_local_path(root)
        listing = await tracker._inspect_remote_directory(remote)
        root_checked = bool(listing.get("checked") and not listing.get("unavailable_servers"))
        checked = root_checked
        remote_dirs = {name.casefold(): name for name in listing.get("dirs") or []}
        local_dirs = {d.name.casefold(): d.name for d in root.iterdir() if d.is_dir()} if root.is_dir() else {}
        folders = {**remote_dirs, **local_dirs}

        def has_video(files):
            return any(Path(name).suffix.lower() in AutomationService.VIDEO_EXTS for name in files)

        missing = []
        inspected = False
        for key, name in folders.items():
            if not (tracker._is_quality_folder_name(name) or key.endswith(("softsub", "hardsub"))):
                continue
            inspected = True
            if key in local_dirs and has_video(f.name for f in (root / name).iterdir() if f.is_file()):
                continue
            verified = root_checked
            if key in remote_dirs:
                info = await tracker._inspect_remote_directory(f"{remote.rstrip('/')}/{remote_dirs[key]}")
                if has_video(info.get("files") or []):
                    continue
                if not info.get("checked") or info.get("unavailable_servers"):
                    verified = False
            if verified:
                missing.append(name)
            else:
                checked = False
        return sorted(missing, key=str.casefold), checked and inspected

    @classmethod
    async def build_report(cls, report_date: date | str | None = None) -> str:
        if report_date is None:
            target_day = datetime.now(cls.timezone()).date()
        elif isinstance(report_date, date):
            target_day = report_date
        else:
            target_day = date.fromisoformat(str(report_date))

        events = cls._read_day(target_day.isoformat())

        def esc(value: Any) -> str:
            return html.escape(str(value or "—"))

        def media_key(item: dict[str, Any]) -> tuple[str, str]:
            title = str(item.get("media_title") or "Media").strip()
            episode = str(item.get("episode") or "").strip()
            if not episode:
                from services.automation_service import AutomationService

                season = AutomationService.SEASON_DIR_REGEX.fullmatch(str(item.get("season") or ""))
                episode = AutomationService.extract_episode_tag(
                    str(item.get("file_name") or ""),
                    fallback_season=int(season[1]) if season else None,
                ) or "فیلم"
            return title, episode

        media: dict[tuple[str, str, str], Path | None] = {}
        folders: set[tuple[str, str]] = set()
        targets: set[tuple[str, str]] = set()
        for item in events:
            event = item.get("event")
            category = str(item.get("category") or "").strip().title()
            if event in {"quality_added", "softsub_created", "hardsub_created"}:
                key = (category, *media_key(item))
                media.setdefault(key, None)
                if item.get("path"):
                    parent = Path(item["path"]).parent
                    media[key] = next(
                        (folder for folder in (parent, *parent.parents)
                         if folder.name.casefold() == str(item.get("season") or key[1]).casefold()),
                        parent.parent,
                    )
            title = str(item.get("media_title") or "").strip()
            if event == "automation_folder_mirrored":
                folders.add((title, str(item.get("season") or "").strip()))
            if title and category in ("Series", "Anime"):
                targets.add((category, str(item.get("folder_title") or title)))

        lines = [f"📊 <b>گزارش روزانه</b>  ·  <code>{target_day.isoformat()}</code>"]
        if media:
            lines.extend(["", f"🎬 <b>فیلم‌ها و قسمت‌های به‌روز‌شده ({len(media)})</b>"])
            from services.eztv_tracker_service import eztv_tracker_service as tracker

            shows = {
                (show["category"], tracker._show_folder_name(show).casefold(), show["season"]): show
                for show in tracker.get_shows()
            }
            for (category, title, episode), root in sorted(media.items())[:45]:
                lines.append(f"• <b>{esc(title)}</b>  ·  <code>{esc(episode)}</code>")
                match = cls._episode_re.fullmatch(episode)
                try:
                    if match:
                        season, number = int(match[1]), int(match[2])
                        show = shows.get((category, title.casefold(), season))
                        if show is None:
                            if root is None:
                                lines.append("   ⚠️ مسیر پوشهٔ فصل مشخص نیست")
                                continue
                            show = {"season": season, "qualities": []}
                        status = await tracker._episode_status(show, number, root)
                        lines.extend("   " + line for line in tracker.episode_report_lines(status))
                        continue
                    missing, checked = await cls._remaining_movie_folders(root)
                except OSError:
                    logging.exception("Could not inspect media folder %s", root)
                    missing, checked = [], False
                if missing:
                    lines.append("   کیفیت‌های باقی‌مانده: " + esc("، ".join(missing)))
                elif checked:
                    lines.append("   ✅ همهٔ کیفیت‌ها موجودند")
                if not checked:
                    lines.append("   ⚠️ بررسی کیفیت‌ها کامل نشد")
            if len(media) > 45:
                lines.append(f"و {len(media) - 45} مورد دیگر")

        if folders:
            lines.extend(["", f"📁 <b>پوشه‌های همگام‌شده ({len(folders)})</b>"])
            for title, season in sorted(folders)[:35]:
                lines.append(f"• {esc(title)}" + (f"  ·  <code>{esc(season)}</code>" if season else ""))
            if len(folders) > 35:
                lines.append(f"و {len(folders) - 35} مورد دیگر")

        index_lines = await series_index_lines(targets, limit=24)
        lines.extend(index_lines)
        if not (media or folders or index_lines):
            lines.extend(["", "برای این روز فعالیت قابل‌نمایشی ثبت نشده است."])
        return "\n".join(lines)
