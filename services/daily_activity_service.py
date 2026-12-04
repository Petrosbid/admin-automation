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
                match = cls._episode_re.search(str(item.get("file_name") or ""))
                episode = (
                    f"S{int(match.group(1)):02d}E{int(match.group(2)):02d}"
                    if match else "فیلم"
                )
            return title, episode

        def quality_label(item: dict[str, Any]) -> str:
            folder = str(item.get("quality_folder") or "").strip()
            ignored = {"softsub", "hardsub", "srt", "sub"}
            if folder and folder.casefold() not in ignored:
                if re.search(
                    r"(?i)(2160p|1080p|720p|480p|360p|fullhd)",
                    folder,
                ):
                    return folder

            source_text = " ".join(
                str(item.get(key) or "")
                for key in ("file_name", "source", "path")
            )
            match = re.search(
                r"(?i)(?<!\d)(2160p|1080p|720p|480p|360p|fullhd)(?![a-z0-9])",
                source_text,
            )
            if not match:
                return ""
            quality = "FullHD" if match.group(1).lower() == "fullhd" else match.group(1).lower()
            if re.search(r"(?i)(x265|hevc)", source_text):
                quality += "-x265"
            return quality

        labels = {
            "quality_added": "کیفیت جدید",
            "softsub_created": "سافت‌ساب",
            "hardsub_created": "هاردساب",
        }
        media: dict[tuple[str, str], dict[str, set[str]]] = {}
        folders: set[tuple[str, str]] = set()
        targets: set[tuple[str, str]] = set()
        for item in events:
            event = item.get("event")
            if event in labels:
                qualities = media.setdefault(media_key(item), {}).setdefault(event, set())
                quality = quality_label(item)
                if quality:
                    qualities.add(quality)
            title = str(item.get("media_title") or "").strip()
            if event == "automation_folder_mirrored":
                folders.add((title, str(item.get("season") or "").strip()))
            category = str(item.get("category") or "").strip().title()
            if title and category in ("Series", "Anime"):
                targets.add((category, str(item.get("folder_title") or title)))

        lines = [f"📊 <b>گزارش روزانه</b>  ·  <code>{target_day.isoformat()}</code>"]
        if media:
            lines.extend(["", f"🎬 <b>فیلم‌ها و قسمت‌های به‌روز‌شده ({len(media)})</b>"])
            for (title, episode), changes in sorted(media.items())[:45]:
                lines.append(f"• <b>{esc(title)}</b>  ·  <code>{esc(episode)}</code>")
                details = []
                for event, label in labels.items():
                    if event in changes:
                        names = "، ".join(sorted(changes[event], key=str.casefold))
                        details.append(f"{label} {esc(names)}" if names else label)
                lines.append("   " + "  |  ".join(details))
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
