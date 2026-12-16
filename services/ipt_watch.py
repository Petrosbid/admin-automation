"""One-shot private RSS requests, independent of the scheduled series tracker."""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

from core.config_loader import cfg
from core.queue_manager import queue_engine
from services.downloader_service import is_ipt_download


_QUALITY = re.compile(r"\b(2160p|1080p|720p|480p|full hd|fullhd|fhd|4k|uhd)\b")
_ALIASES = {"full hd": "1080p", "fullhd": "1080p", "fhd": "1080p", "4k": "2160p", "uhd": "2160p"}
_EPISODE = re.compile(r"\b(?:s(\d{1,2}) ?e|(\d{1,2})x)(\d{1,3})\b")
_METADATA = re.compile(
    r"(?:(?:extended|directors cut|remastered|uncut|unrated|repack|proper|complete|"
    r"imax|multi|web dl|webrip|blu ?ray|hdr(?:10)?|dv) )*"
)


def _normalize(text: str) -> str:
    text = text.casefold().replace("’", "").replace("'", "")
    text = re.sub(r"[\W_]+", " ", text).strip()
    return _EPISODE.sub(
        lambda m: f"s{int(m[1] or m[2]):02d}e{int(m[3]):02d}", text
    )


def parse_watch_query(text: str) -> tuple[str, str]:
    if not text or len(text) > 180 or "\n" in text.strip() or "://" in text:
        raise ValueError("نام و کیفیت را در یک خط بفرستید. نمونه: Dune 2021 2160p")
    title = _normalize(text)
    quality = _QUALITY.search(title)
    if not quality or quality.end() != len(title) or not quality.start():
        raise ValueError("بعد از نام، یک کیفیت بنویسید. نمونه: Severance S02E03 FullHD")
    title = title[:quality.start()].strip()
    episode = _EPISODE.search(title)
    if episode and (not episode.start() or episode.end() != len(title)):
        raise ValueError("شمارهٔ قسمت را بعد از نام و قبل از کیفیت بنویسید. نمونه: Severance S02E03 FullHD")
    return title, _ALIASES.get(quality[0], quality[0])


def matches_watch(title: str, quality: str, release: str) -> bool:
    name = _normalize(re.sub(r"^\s*\[[^]]+\]\s*", "", release))
    # A 1080p encode may mention its UHD source. Prefer the actual resolution.
    tags = _QUALITY.findall(name)
    resolution = next((tag for tag in tags if tag.endswith("p")), tags[0] if tags else "")
    if _ALIASES.get(resolution, resolution) != quality:
        return False

    # Match the entire title before the year/episode or release metadata.
    # An explicit year or episode in the request must also match.
    episode = _EPISODE.search(title)
    base = title[:episode.start()].strip() if episode else title
    if not name.startswith(base + " "):
        return False
    rest = name[len(base):].strip()
    if not re.search(r"\b(?:19|20)\d{2}$", base):
        rest = re.sub(r"^(?:19|20)\d{2} ", "", rest)
    if episode:
        return rest.startswith(episode[0] + " ") and not re.match(
            r"s\d+e\d+ (?:s\d+)?e?\d{1,3}\b", rest
        )
    if _EPISODE.match(rest) or re.match(r"s\d{1,2}\b", rest):
        return True
    prefix = _QUALITY.split(rest, maxsplit=1)[0]
    return bool(_METADATA.fullmatch(prefix))


class IPTWatchService:
    def __init__(self):
        self._changed = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    @property
    def interval(self) -> int:
        try:
            return max(10, int(cfg.get("eztv_tracker", "ipt_watch_interval_seconds", 30)))
        except (ValueError, TypeError):
            return 30

    @property
    def path(self) -> Path:
        return cfg.data_dir / "_state" / "ipt_watches.json"

    def _read(self) -> dict:
        path = self.path
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _save(self, watches: dict):
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(watches, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)

    def pending(self, chat_id: int, user_id: int) -> dict:
        return {key: item for key, item in self._read().items()
                if item["chat_id"] == chat_id and item["user_id"] == user_id}

    async def add(self, chat_id: int, user_id: int, title: str, quality: str, destination: Path) -> bool:
        if not os.environ.get("IPTORRENTS_RSS_URL", "").strip():
            raise ValueError("آدرس RSS خصوصی در فایل .env تنظیم نشده است.")
        item = dict(chat_id=chat_id, user_id=user_id, title=title, quality=quality, destination=str(destination))
        async with self._lock:
            watches = self._read()
            if item in watches.values():
                return False
            watches[uuid.uuid4().hex[:12]] = item
            self._save(watches)
            self._changed.set()
            return True

    async def cancel(self, chat_id: int, user_id: int, key: str) -> bool:
        async with self._lock:
            watches = self._read()
            item = watches.get(key)
            if not item or item["chat_id"] != chat_id or item["user_id"] != user_id:
                return False
            del watches[key]
            self._save(watches)
            return True

    @staticmethod
    async def _notify(bot, chat_id, text):
        try:
            await bot.send_message(chat_id, text, parse_mode=None, disable_web_page_preview=True)
        except Exception:
            logging.warning("Could not deliver private RSS notification")

    async def poll_once(self, bot, fetch):
        from bot.download_handlers import _enqueue_batch_downloads

        watches = self._read()
        if not watches:
            return
        releases = await fetch()
        notices = []
        # Re-read after the network wait so cancelled requests cannot be submitted.
        async with self._lock:
            current = self._read()
            for key, item in watches.items():
                if key not in current or item["user_id"] not in cfg.get("telegram", "admin_ids", []):
                    continue
                release = next((r for r in releases if is_ipt_download(r["link"])
                                and matches_watch(item["title"], item["quality"], r["title"])), None)
                if not release:
                    continue
                destination = Path(item["destination"])
                active = next((task for task in queue_engine.tasks.values()
                               if task.queue_type == "download" and not task.is_finished and not task.is_cancelled
                               and task.args[2:4] == (release["link"], destination)), None)
                if active:
                    task_id = active.task_id
                else:
                    task_id, = await _enqueue_batch_downloads(
                        bot, item["chat_id"], [release["link"]], destination,
                        private_torrent=True, release_title=release["title"], priority_top=True,
                    )
                del current[key]
                self._save(current)
                notices.append((
                    item["chat_id"],
                    f"🔐 مورد درخواستی در صف دانلود است.\n{release['title'][:250]}\n📂 {destination}\n🆔 {task_id}",
                ))
        await asyncio.gather(*(self._notify(bot, chat_id, text) for chat_id, text in notices))

    async def _loop(self, bot, fetch):
        last_notice = 0
        while True:
            self._changed.clear()
            try:
                if not self._read():
                    await self._changed.wait()
                    continue
                await self.poll_once(bot, fetch)
                delay = self.interval
            except Exception as exc:
                logging.warning("Private RSS watch failed (%s)", type(exc).__name__)
                delay = max(60, self.interval)
                if time.time() - last_notice >= 1800:
                    last_notice = time.time()
                    for admin in cfg.get("telegram", "admin_ids", []):
                        await self._notify(bot, admin, "⚠️ بررسی درخواست‌های RSS خصوصی ناموفق بود. دوباره تلاش می‌کنم.")
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=delay)
            except TimeoutError:
                pass

    def start(self, bot, fetch):
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop(bot, fetch), name="ipt-watch")

    async def stop(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
