import asyncio
import html
import inspect
import logging
import re
import sys
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Coroutine
from urllib.parse import parse_qs, unquote, urlsplit
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config_loader import cfg
from aiogram.types import Message
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest

# نگهداری زمان آخرین ویرایش برای هر پیام: {(chat_id, message_id): (last_time, last_text)}
_MESSAGE_EDIT_CACHE: dict[tuple[int, int], tuple[float, str]] = {}
_CHAT_EDIT_NEXT_ALLOWED: dict[int, float] = {}
_CHAT_EDIT_LOCKS: dict[int, asyncio.Lock] = {}


def _record_daily_activity(event: str, **details):
    try:
        from services.daily_activity_service import DailyActivityService
        DailyActivityService.record(event, **details)
    except Exception:
        logging.exception("Could not record queue activity event %s", event)



async def safe_throttled_edit_text(
    msg: Message,
    new_text: str,
    min_interval_sec: float = 8.0,
    force: bool = False,
    **kwargs
) -> bool:
    """
    Throttle status edits across the whole chat, not just per message.
    This is important when several automation batches run at the same time.
    FloodWait pauses every status editor for that chat until Telegram allows
    another request. Intermediate progress updates are dropped; the next
    watcher cycle will send the latest state.
    """
    if not msg:
        return False

    chat_id = msg.chat.id
    key = (chat_id, msg.message_id)
    lock = _CHAT_EDIT_LOCKS.setdefault(chat_id, asyncio.Lock())

    async with lock:
        last_time, last_text = _MESSAGE_EDIT_CACHE.get(key, (0.0, ""))
        if new_text == last_text:
            return False

        now = time.monotonic()
        next_allowed = max(
            _CHAT_EDIT_NEXT_ALLOWED.get(chat_id, 0.0),
            last_time + max(0.0, min_interval_sec),
        )
        if not force and now < next_allowed:
            return False

        try:
            await msg.edit_text(new_text[:4000], **kwargs)
            sent_at = time.monotonic()
            _MESSAGE_EDIT_CACHE[key] = (sent_at, new_text)
            _CHAT_EDIT_NEXT_ALLOWED[chat_id] = sent_at + max(0.0, min_interval_sec)
            return True

        except TelegramRetryAfter as exc:
            wait_seconds = max(1.0, float(getattr(exc, "retry_after", 15)))
            retry_at = time.monotonic() + wait_seconds + 0.5
            _CHAT_EDIT_NEXT_ALLOWED[chat_id] = max(
                _CHAT_EDIT_NEXT_ALLOWED.get(chat_id, 0.0),
                retry_at,
            )
            logging.warning(
                "Telegram chat %s is rate-limited; status edits paused for %.1f seconds.",
                chat_id,
                wait_seconds,
            )
            return False

        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                sent_at = time.monotonic()
                _MESSAGE_EDIT_CACHE[key] = (sent_at, new_text)
                _CHAT_EDIT_NEXT_ALLOWED[chat_id] = sent_at + max(0.0, min_interval_sec)
            return False

        except Exception as exc:
            logging.debug("Could not update status message %s: %s", key, exc)
            return False
# کش موقت مسیرها برای دکمه‌های شیشه‌ای نوتیفیکیشن‌ها (حفظ در برابر Hot-Reload)
NOTIF_PATH_REGISTRY: dict[str, str] = getattr(
    sys.modules.get(__name__), "NOTIF_PATH_REGISTRY", {}
)
PENDING_SERVER_SELECTIONS: dict[str, dict] = getattr(
    sys.modules.get(__name__), "PENDING_SERVER_SELECTIONS", {}
)
if "_SERIES_SERVERS" not in globals():
    _SERIES_SERVERS: dict[tuple, str] = {}

# Context inherited by child asyncio tasks created during an automation job.
if "_CURRENT_AUTOMATION_BATCH_ID" not in globals():
    _CURRENT_AUTOMATION_BATCH_ID: ContextVar[str | None] = ContextVar(
        "current_automation_batch_id",
        default=None,
    )
    _CURRENT_AUTOMATION_NOTIFY_COMPLETION: ContextVar[bool] = ContextVar(
        "current_automation_notify_completion",
        default=True,
    )


def register_notif_path(path_obj: Path | str) -> str:
    token = uuid.uuid4().hex[:8]
    NOTIF_PATH_REGISTRY[token] = str(Path(path_obj).resolve())
    if len(NOTIF_PATH_REGISTRY) > 500:
        oldest_key = next(iter(NOTIF_PATH_REGISTRY))
        NOTIF_PATH_REGISTRY.pop(oldest_key, None)
    return token


@dataclass
class QueueTask:
    task_id: str
    queue_type: str          # 'download' | 'mkvtoolnix' | 'handbrake' | 'upload'
    title: str
    func: Callable[..., Coroutine[Any, Any, Any]]
    args: tuple = field(default_factory=tuple)
    kwargs: dict = field(default_factory=dict)
    status: str = "⏳ در انتظار"
    progress: str = "0%"
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))
    started_ts: float = 0.0
    finished_ts: float = 0.0
    error: str | None = None
    result: Any = None
    is_finished: bool = False
    is_cancelled: bool = False
    running_asyncio_task: asyncio.Task | None = None
    notify_completion: bool = True
    batch_id: str | None = None
    awaiting_server_selection: bool = False
    download_name: str = ""
    manual_eztv_key: str = ""
    download_work_dir: Path | None = None

    @property
    def elapsed_str(self) -> str:
        if self.started_ts <= 0:
            return "00:00"
        end_t = self.finished_ts if self.finished_ts > 0 else time.time()
        total_sec = max(0, int(end_t - self.started_ts))
        m, s = divmod(total_sec, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"


def download_display_name(task: QueueTask) -> str:
    """Use files from this task's private work directory while it is downloading."""
    work_dir = getattr(task, "download_work_dir", None)
    if work_dir is not None:
        try:
            names = {
                path.name.removesuffix(".aria2").removesuffix(".!qB")
                for path in work_dir.rglob("*")
                if path.is_file() and not (path.name.startswith(".") and path.suffix == ".parts")
            }
        except OSError:
            names = set()
        if names:
            if any(isinstance(arg, str) and "drive.google.com" in arg for arg in task.args):
                names = {re.sub(r"[a-z0-9_]{8}\.part$", "", name) for name in names}
            return ", ".join(sorted(names, key=str.casefold))

    name = getattr(task, "download_name", "")
    if name:
        return name
    for arg in task.args:
        if not isinstance(arg, str):
            continue
        target = arg.strip()
        lower = target.lower()
        if lower.startswith(("http://", "https://", "magnet:")):
            try:
                parsed = urlsplit(target)
            except ValueError:
                continue
            if parsed.scheme == "magnet":
                return next(iter(parse_qs(parsed.query).get("dn", ())), task.title)
            if parsed.hostname in {"drive.google.com", "mega.nz", "mega.co.nz"}:
                return task.title
            return Path(unquote(parsed.path)).name or task.title
        if lower.endswith(".torrent"):
            return Path(target).name
    return task.title


if "_CURRENT_DOWNLOAD_TASK" not in globals():
    _CURRENT_DOWNLOAD_TASK: ContextVar[QueueTask | None] = ContextVar(
        "current_download_task", default=None
    )


def set_download_batch(batch_id: str) -> None:
    task = _CURRENT_DOWNLOAD_TASK.get()
    if task is not None:
        task.batch_id = batch_id


def set_download_work_dir(path: Path | None) -> None:
    task = _CURRENT_DOWNLOAD_TASK.get()
    if task is not None:
        if path is None and getattr(task, "download_work_dir", None) is not None:
            task.download_name = download_display_name(task)
        task.download_work_dir = path


def set_download_file_name(name: str) -> None:
    task = _CURRENT_DOWNLOAD_TASK.get()
    if task is not None and name:
        task.download_name = name


class QueueManager:
    QUEUE_TYPES = ("download", "ftp_download", "mkvtoolnix", "handbrake", "upload")

    QUEUE_LABELS = {
        "mkvtoolnix": "🎬 سافت‌ساب (MKVToolNix)",
        "handbrake": "🔥 هاردساب / انکود (HandBrake)",
        "ftp_download": "📥 دانلود از سرور (FTP)",
        "download": "📥 دانلود فایل",
        "upload": "☁️ آپلود به سرور (FTP)",
    }

    def __init__(self):
        self.tasks: dict[str, QueueTask] = {}
        self.pending_lists: dict[str, list[str]] = {q: [] for q in self.QUEUE_TYPES}
        self._events: dict[str, asyncio.Event] = {q: asyncio.Event() for q in self.QUEUE_TYPES}
        self._locks: dict[str, asyncio.Lock] = {q: asyncio.Lock() for q in self.QUEUE_TYPES}
        self._workers: list[asyncio.Task] = []
        self._worker_meta: dict[asyncio.Task, tuple[str, int]] = {}
        self._bot: Bot | None = None

    def _ensure_internal_structures(self):
        """تضمین وجود ساختارهای داخلی در صورت ارتقای کلاس هنگام Hot-Reload"""
        if not hasattr(self, "_worker_meta") or self._worker_meta is None:
            self._worker_meta = {}
        for q in self.QUEUE_TYPES:
            if q not in self.pending_lists:
                self.pending_lists[q] = []
            if q not in self._events:
                self._events[q] = asyncio.Event()
            if q not in self._locks:
                self._locks[q] = asyncio.Lock()

    def set_bot(self, bot: Bot):
        self._bot = bot

    def _get_target_chat_ids(self) -> list[int]:
        self._ensure_internal_structures()
        raw_admins = cfg.get("telegram", "admin_ids", [])
        chat_ids: set[int] = set()

        if isinstance(raw_admins, (int, str)):
            try:
                chat_ids.add(int(str(raw_admins).strip()))
            except ValueError:
                pass
        elif isinstance(raw_admins, list):
            for item in raw_admins:
                try:
                    chat_ids.add(int(str(item).strip()))
                except ValueError:
                    pass

        return list(chat_ids)

    async def add_task(
        self,
        queue_type: str,
        title: str,
        func: Callable,
        *args,
        priority_top: bool = False,
        notify_completion: bool | None = None,
        batch_id: str | None = None,
        download_name: str = "",
        **kwargs
    ) -> QueueTask:
        self._ensure_internal_structures()
        if queue_type not in self.QUEUE_TYPES:
            queue_type = "download"

        # تضمین زنده بودن ورکرها قبل از افزودن تسک
        self.start_workers()

        task_id = uuid.uuid4().hex[:8]
        while task_id in self.tasks:
            task_id = uuid.uuid4().hex[:8]
        effective_notify_completion = (
            _CURRENT_AUTOMATION_NOTIFY_COMPLETION.get()
            if notify_completion is None
            else bool(notify_completion)
        )
        effective_batch_id = (
            batch_id
            if batch_id is not None
            else _CURRENT_AUTOMATION_BATCH_ID.get()
        )

        task = QueueTask(
            task_id=task_id,
            queue_type=queue_type,
            title=title,
            func=func,
            args=args,
            kwargs=kwargs,
            notify_completion=effective_notify_completion,
            batch_id=effective_batch_id,
            download_name=download_name,
        )
        self.tasks[task_id] = task
        _record_daily_activity(
            "task_queued",
            task_id=task.task_id,
            queue_type=task.queue_type,
            title=task.title,
        )

        async with self._locks[queue_type]:
            if priority_top:
                self.pending_lists[queue_type].insert(0, task_id)
            else:
                self.pending_lists[queue_type].append(task_id)
            self._events[queue_type].set()

        return task

    def move_pending_task(self, task_id: str, direction: str) -> bool:
        task = self.tasks.get(task_id)
        if not task or "انتظار" not in task.status:
            return False

        p_list = self.pending_lists.get(task.queue_type, [])
        if task_id not in p_list:
            return False

        idx = p_list.index(task_id)
        if direction == "top" and idx > 0:
            p_list.pop(idx)
            p_list.insert(0, task_id)
            self._events[task.queue_type].set()
            return True
        elif direction == "up" and idx > 0:
            p_list[idx - 1], p_list[idx] = p_list[idx], p_list[idx - 1]
            self._events[task.queue_type].set()
            return True
        elif direction == "down" and idx < len(p_list) - 1:
            p_list[idx + 1], p_list[idx] = p_list[idx], p_list[idx + 1]
            self._events[task.queue_type].set()
            return True
        return False

    def get_pending_position(self, task_id: str) -> tuple[int, int]:
        task = self.tasks.get(task_id)
        if not task:
            return 0, 0
        p_list = self.pending_lists.get(task.queue_type, [])
        if task_id not in p_list:
            return 0, len(p_list)
        return p_list.index(task_id) + 1, len(p_list)

    def _rebuild_orphaned_pending_lists(self):
        """
        اگر به هر دلیلی تسکی وضعیت «در انتظار» دارد اما آیدی آن در pending_lists جا افتاده است،
        آن را خودکار به لیست نوبت برمی‌گرداند تا هرگز تسکی در حالت انتظار قفل نشود.
        """
        for tid, t in list(self.tasks.items()):
            if (
                not t.is_finished
                and not t.is_cancelled
                and not getattr(t, "awaiting_server_selection", False)
                and "انتظار" in str(t.status)
            ):
                q_type = t.queue_type if t.queue_type in self.QUEUE_TYPES else "download"
                if tid not in self.pending_lists[q_type]:
                    self.pending_lists[q_type].append(tid)
                    self._events[q_type].set()

    async def _pop_next_pending(self, queue_type: str) -> QueueTask | None:
        while True:
            self._ensure_internal_structures()
            async with self._locks[queue_type]:
                while self.pending_lists[queue_type]:
                    tid = self.pending_lists[queue_type].pop(0)
                    t = self.tasks.get(tid)
                    if (
                        t
                        and not t.is_cancelled
                        and not t.is_finished
                        and not getattr(t, "awaiting_server_selection", False)
                        and t.running_asyncio_task is None
                    ):
                        # اگر هنوز تسک دیگری در لیست هست، Event را روشن نگه دار تا ورکر موازی بعدی هم بلافاصله بردارد
                        if self.pending_lists[queue_type]:
                            self._events[queue_type].set()
                        else:
                            self._events[queue_type].clear()
                        return t
                self._events[queue_type].clear()

            # به جای خوابیدن ابدی، هر ۱.۵ ثانیه بیدار شو و لیست انتظار را چک کن (ضد قفل شدن پس از Hot-Reload)
            try:
                await asyncio.wait_for(self._events[queue_type].wait(), timeout=1.5)
            except asyncio.TimeoutError:
                self._rebuild_orphaned_pending_lists()

    @staticmethod
    def _build_notification_kb(
        queue_type: str,
        target_file: Path | None = None,
        target_dir: Path | None = None
    ) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()

        folder_to_open = target_dir
        if folder_to_open is None and target_file is not None:
            folder_to_open = target_file.parent if target_file.is_file() else target_file

        if folder_to_open and folder_to_open.exists():
            dir_token = register_notif_path(folder_to_open)
            builder.row(
                InlineKeyboardButton(
                    text=f"📂 باز کردن پوشه ({folder_to_open.name[:22]})",
                    callback_data=f"ntf:open:{dir_token}"
                )
            )
            if queue_type == "download":
                auto_dir = folder_to_open.parent if re.match(r"^[Ss]\d{1,2}$", folder_to_open.parent.name) else folder_to_open
                auto_token = register_notif_path(auto_dir)
                builder.row(
                    InlineKeyboardButton(
                        text="🚀 اتوماسیون هوشمند روی این پوشه",
                        callback_data=f"ntf:sauto:{auto_token}"
                    )
                )

        if queue_type in ("mkvtoolnix", "handbrake") and target_file and target_file.is_file():
            file_token = register_notif_path(target_file)
            builder.row(
                InlineKeyboardButton(
                    text="☁️ آپلود سریع این فایل به سرور",
                    callback_data=f"ntf:up:{file_token}"
                )
            )

        builder.row(
            InlineKeyboardButton(
                text="📊 وضعیت صف‌ها",
                callback_data="menu:queues"
            ),
            InlineKeyboardButton(
                text="🗑 حذف این پیام",
                callback_data="ntf:del_msg"
            )
        )
        return builder.as_markup()

    @staticmethod
    def _build_server_selection_kb(task_id: str, servers: list[dict]) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
        for server in servers:
            server_id = str(server.get("id", "")).strip()
            server_name = str(server.get("name") or server_id or "سرور").strip()
            if not server_id:
                continue
            buttons = [
                InlineKeyboardButton(
                    text=f"✅ انتخاب {server_name[:24]}",
                    callback_data=f"qsv:{task_id}:{server_id}",
                )
            ]
            public_url = str(server.get("public_url") or "").strip()
            if public_url.startswith(("http://", "https://")):
                buttons.append(
                    InlineKeyboardButton(
                        text="🔗 لینک پوشه",
                        url=public_url,
                    )
                )
            builder.row(*buttons)
        builder.row(InlineKeyboardButton(text="📊 مشاهده صف‌ها", callback_data="menu:queues"))
        return builder.as_markup()

    async def resume_task_with_server(self, task_id: str, server_id: str) -> bool:
        """Resume a paused upload task after an administrator selects one of its matching servers."""
        if task_id.startswith("group-"):
            waiting = [(tid, info) for tid, info in PENDING_SERVER_SELECTIONS.items()
                       if info.get("prompt_id") == task_id and tid in self.tasks]
            if not waiting or server_id not in waiting[0][1]["group_key"][2]:
                return False
            _SERIES_SERVERS[waiting[0][1]["group_key"]] = server_id
            if len(_SERIES_SERVERS) > 500:
                _SERIES_SERVERS.pop(next(iter(_SERIES_SERVERS)))
            resumed = False
            for tid, _ in waiting:
                if await self.resume_task_with_server(tid, server_id):
                    resumed = True
            return resumed
        task = self.tasks.get(str(task_id))
        pending = PENDING_SERVER_SELECTIONS.get(str(task_id))
        if (
            not task
            or not pending
            or not getattr(task, "awaiting_server_selection", False)
            or task.is_finished
            or task.is_cancelled
        ):
            return False

        allowed_ids = {
            str(item.get("id", ""))
            for item in pending.get("servers", [])
            if item.get("id")
        }
        if str(server_id) not in allowed_ids:
            return False

        async with self._locks[task.queue_type]:
            task.kwargs["server_id"] = str(server_id)
            task.awaiting_server_selection = False
            task.status = "⏳ در انتظار"
            task.progress = f"مقصد انتخاب شد: {server_id}"
            task.started_ts = 0.0
            task.finished_ts = 0.0
            task.is_finished = False
            task.is_cancelled = False
            PENDING_SERVER_SELECTIONS.pop(str(task_id), None)
            self.pending_lists[task.queue_type].append(str(task_id))
            self._events[task.queue_type].set()
        return True

    async def _notify_admins(self, html_text: str, reply_markup: InlineKeyboardMarkup | None = None):
        if not self._bot:
            return

        if reply_markup is None:
            kb = InlineKeyboardBuilder()
            kb.row(
                InlineKeyboardButton(text="📊 وضعیت صف‌ها", callback_data="menu:queues"),
                InlineKeyboardButton(text="🗑 حذف این پیام", callback_data="ntf:del_msg"),
            )
            reply_markup = kb.as_markup()

        target_ids = self._get_target_chat_ids()
        for admin_id in target_ids:
            try:
                await self._bot.send_message(
                    chat_id=admin_id,
                    text=html_text[:4000],
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True
                )
            except Exception as e:
                logging.warning(f"HTML notification fallback for {admin_id}: {e}")
                try:
                    plain = re.sub(r"<[^>]+>", "", html_text)
                    await self._bot.send_message(
                        chat_id=admin_id,
                        text=plain[:4000],
                        reply_markup=reply_markup,
                        disable_web_page_preview=True
                    )
                except Exception as e2:
                    logging.error(f"Failed to send notification to {admin_id}: {e2}")

    async def _send_completion_notification(self, task: QueueTask, res: Any):
        if getattr(task, "batch_id", None):
            return

        section_label = html.escape(self.QUEUE_LABELS.get(task.queue_type, task.queue_type.upper()))
        safe_title = html.escape(str(task.title))
        safe_id = html.escape(str(task.task_id))
        elapsed = task.elapsed_str

        local_ref_path: Path | None = None
        for arg in task.args:
            if isinstance(arg, Path) and arg.exists():
                local_ref_path = arg
            elif isinstance(arg, list) and arg and isinstance(arg[0], Path) and arg[0].exists():
                local_ref_path = arg[0]

        if task.queue_type == "upload":
            target_dir = local_ref_path.parent if (local_ref_path and local_ref_path.is_file()) else local_ref_path
            kb = self._build_notification_kb("upload", target_file=local_ref_path, target_dir=target_dir)

            if isinstance(res, list) and res:
                links_block = "\n".join([f"🔗 <code>{html.escape(str(u))}</code>" for u in res[:20]])
                extra = f"\n<i>... و {len(res) - 20} لینک دیگر</i>" if len(res) > 20 else ""
                await self._notify_admins(
                    f"☁️ <b>آپلود به سرور با موفقیت تکمیل شد!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🆔 کد تسک: <code>{safe_id}</code>  ▏  ⏱ زمان: <code>{elapsed}</code>\n"
                    f"📌 عنوان: <code>{safe_title}</code>\n\n"
                    f"📥 <b>لینک‌های مستقیم دانلود ({len(res)} فایل):</b>\n{links_block}{extra}",
                    reply_markup=kb
                )
            else:
                await self._notify_admins(
                    f"☁️ <b>آپلود با موفقیت انجام شد!</b>\n"
                    f"🆔 کد: <code>{safe_id}</code>  ▏  ⏱ زمان: <code>{elapsed}</code>\n"
                    f"📌 عنوان: <code>{safe_title}</code>",
                    reply_markup=kb
                )
            return

        out_path: Path | None = None
        download_files: list[Path] = []
        if task.queue_type in ("download", "ftp_download"):
            if isinstance(res, (Path, str)) and res and Path(res).is_file():
                download_files = [Path(res)]
            elif isinstance(res, list):
                download_files = [path for path in res if isinstance(path, Path)]
            out_path = next((path for path in download_files if path.is_file()), None)
            if out_path is None and isinstance(res, (Path, str)) and res and Path(res).is_dir():
                out_path = Path(res)
            if out_path is None and local_ref_path is not None and local_ref_path.is_dir():
                out_path = local_ref_path
        elif isinstance(res, Path):
            out_path = res
        elif isinstance(res, str) and res.strip():
            try:
                p = Path(res)
                if p.exists():
                    out_path = p
            except Exception:
                pass
        elif isinstance(res, list) and len(res) > 0:
            try:
                p = Path(str(res[0]))
                if p.exists():
                    out_path = p
            except Exception:
                pass

        if out_path is None:
            out_path = local_ref_path

        target_file_for_kb: Path | None = None
        target_dir_for_kb: Path | None = None
        details = ""

        if out_path and out_path.exists():
            if out_path.is_file():
                target_file_for_kb = out_path
                target_dir_for_kb = out_path.parent
                size_mb = out_path.stat().st_size / (1024 * 1024)
                details = (
                    f"\n📄 <b>نام فایل:</b>\n<code>{html.escape(out_path.name)}</code>\n"
                    f"📂 <b>محل ذخیره:</b>\n<code>{html.escape(str(out_path.parent))}</code>\n"
                    f"📦 <b>حجم نهایی:</b> <code>{size_mb:.2f} MB</code>"
                )
            elif out_path.is_dir():
                target_dir_for_kb = out_path
                details = f"\n📂 <b>پوشه مقصد:</b>\n<code>{html.escape(str(out_path))}</code>"
            if out_path.is_dir() and task.queue_type != "download":
                files_in_dir = sorted(
                    [
                        f for f in out_path.rglob("*")
                        if f.is_file() and not f.name.startswith("_") and not f.name.endswith(".aria2")
                    ],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True
                )
                if files_in_dir:
                    newest = files_in_dir[0]
                    target_file_for_kb = newest
                    size_mb = newest.stat().st_size / (1024 * 1024)
                    extra_count = f" (+ {len(files_in_dir) - 1} فایل دیگر)" if len(files_in_dir) > 1 else ""
                    details = (
                        f"\n📄 <b>فایل دانلود شده:</b>\n<code>{html.escape(newest.name)}</code>{extra_count}\n"
                        f"📂 <b>پوشه مقصد:</b>\n<code>{html.escape(str(out_path))}</code>\n"
                        f"📦 <b>حجم فایل:</b> <code>{size_mb:.2f} MB</code>"
                    )

        if task.queue_type == "download":
            header = "📥 <b>دانلود فایل با موفقیت به پایان رسید!</b>"
            if target_file_for_kb is None:
                safe_title = html.escape(download_display_name(task)[:200])
        elif task.queue_type == "mkvtoolnix":
            header = "🎬 <b>عملیات سافت‌ساب (SoftSub) تکمیل شد!</b>"
        elif task.queue_type == "handbrake":
            header = "🔥 <b>عملیات هاردساب / انکود (HandBrake) تکمیل شد!</b>"
        else:
            header = f"✅ <b>عملیات {section_label} تکمیل شد!</b>"

        kb = self._build_notification_kb(
            task.queue_type,
            target_file=target_file_for_kb,
            target_dir=target_dir_for_kb
        )
        msg = (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 کد تسک: <code>{safe_id}</code>  ▏  ⏱ زمان کل: <code>{elapsed}</code>\n"
            f"📌 عنوان: <code>{safe_title}</code>"
            f"{details}"
        )
        if task.queue_type in ("download", "ftp_download") and target_file_for_kb:
            from services.mkv_service import MKVService

            for path in dict.fromkeys([target_file_for_kb, *download_files]):
                entry = ""
                if path != target_file_for_kb:
                    entry = f"\n\n📄 <code>{html.escape(path.name)}</code>"
                entry += f"\n🎞 <b>مدت ویدیو:</b> <code>{await MKVService.playback_duration(path)}</code>"
                if len(msg) + len(entry) > 3800:
                    await self._notify_admins(msg, reply_markup=kb)
                    msg = f"📥 <b>ادامهٔ دانلود تسک</b> <code>{safe_id}</code>"
                    kb = None
                msg += entry
        await self._notify_admins(msg, reply_markup=kb)

    async def _worker_loop(self, queue_type: str, worker_idx: int):
        while True:
            task = await self._pop_next_pending(queue_type)
            if not task:
                continue

            task.started_ts = time.time()
            task.status = f"⚙️ در حال اجرا (W{worker_idx})"
            task.progress = "شروع پردازش..."

            def _prog_cb(msg: str, t=task):
                t.progress = str(msg)

            kwargs = dict(task.kwargs)
            try:
                sig = inspect.signature(task.func)
                if "progress_callback" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    kwargs["progress_callback"] = _prog_cb
            except Exception:
                kwargs["progress_callback"] = _prog_cb

            task_batch_id = getattr(task, "batch_id", None)
            task_notify_completion = bool(getattr(task, "notify_completion", True))
            batch_context_token = _CURRENT_AUTOMATION_BATCH_ID.set(task_batch_id)
            notify_context_token = _CURRENT_AUTOMATION_NOTIFY_COMPLETION.set(
                task_notify_completion
            )
            download_context_token = _CURRENT_DOWNLOAD_TASK.set(
                task if task.queue_type == "download" else None
            )
            try:
                coro = task.func(*task.args, **kwargs)
                run_task = asyncio.create_task(coro)
                task.running_asyncio_task = run_task
                res = await run_task

                task.finished_ts = time.time()
                task.result = res
                task.status = "✅ تکمیل شد"
                task.progress = "100%"
                task.is_finished = True
                result_path = str(res) if isinstance(res, (str, Path)) else ""
                if task.queue_type in ("download", "ftp_download") and isinstance(res, list) and res and isinstance(res[0], Path):
                    result_path = str(res[0])
                _record_daily_activity(
                    "task_completed",
                    task_id=task.task_id,
                    queue_type=task.queue_type,
                    title=task.title,
                    result=result_path,
                )
                if task.queue_type == "upload":
                    _record_daily_activity(
                        "upload_completed",
                        task_id=task.task_id,
                        title=task.title,
                        result=result_path,
                    )

                if task_notify_completion:
                    try:
                        await self._send_completion_notification(task, res)
                    except Exception:
                        logging.exception("Could not send completion notice for %s", task.task_id)

            except asyncio.CancelledError:
                if task.is_finished and asyncio.current_task().cancelling():
                    raise
                task.is_cancelled = True
                task.finished_ts = time.time()
                task.status = "🛑 لغو شد"
                task.progress = "متوقف شده توسط کاربر"
                task.is_finished = True
                _record_daily_activity(
                    "task_cancelled",
                    task_id=task.task_id,
                    queue_type=task.queue_type,
                    title=task.title,
                )
                if asyncio.current_task().cancelling():
                    raise
            except Exception as e:
                if getattr(e, "requires_server_selection", False):
                    server_choices = list(getattr(e, "servers", []) or [])
                    if server_choices:
                        task.awaiting_server_selection = True
                        task.finished_ts = time.time()
                        task.status = "⏳ در انتظار انتخاب سرور"
                        task.progress = "پوشه روی چند سرور پیدا شد؛ منتظر انتخاب مقصد"
                        PENDING_SERVER_SELECTIONS[task.task_id] = {
                            "servers": server_choices,
                            "remote_dir": str(getattr(e, "remote_dir", "")),
                            "task_title": task.title,
                        }
                        pending = PENDING_SERVER_SELECTIONS[task.task_id]
                        prompt_id = task.task_id
                        safe_title = html.escape(str(task.title))
                        if task.queue_type == "upload" and (task_batch_id or "").startswith("series-"):
                            # Group only identical destinations with the same allowed choices.
                            choices = tuple(sorted(str(s["id"]) for s in server_choices if s.get("id")))
                            dest = str(task.args[1]) if len(task.args) > 1 else pending["remote_dir"]
                            key = (task_batch_id, dest, choices)
                            if key in _SERIES_SERVERS:
                                await self.resume_task_with_server(task.task_id, _SERIES_SERVERS[key])
                                continue
                            existing = next((p for p in PENDING_SERVER_SELECTIONS.values()
                                             if p.get("group_key") == key), None)
                            prompt_id = existing["prompt_id"] if existing else "group-" + uuid.uuid4().hex[:12]
                            pending.update(group_key=key, prompt_id=prompt_id)
                            if existing:
                                continue
                            safe_title = f"همهٔ آپلودهای دسته {task_batch_id} در {html.escape(dest)}"
                        safe_path = html.escape(str(getattr(e, "remote_dir", "")))
                        unavailable = list(getattr(e, "unavailable_servers", []) or [])
                        unavailable_note = ""
                        if unavailable:
                            names = "، ".join(
                                html.escape(str(item.get("name") or item.get("id") or "سرور"))
                                for item in unavailable
                            )
                            unavailable_note = (
                                f"\n⚠️ بررسی این سرورها به دلیل خطای اتصال کامل نشد: <b>{names}</b>\n"
                            )
                        await self._notify_admins(
                            f"⚠️ <b>پوشه مقصد روی چند سرور وجود دارد</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"🆔 شناسه: <code>{html.escape(prompt_id)}</code>\n"
                            f"📌 عملیات: <code>{safe_title}</code>\n"
                            f"📂 مسیر: <code>{safe_path}</code>\n"
                            f"{unavailable_note}\n"
                            "لطفاً سرور موردنظر را انتخاب کنید. لینک مستقیم هر پوشه نیز کنار گزینه آن قرار دارد؛ "
                            "پس از انتخاب، عملیات در صف ادامه پیدا می‌کند.",
                            reply_markup=self._build_server_selection_kb(prompt_id, server_choices),
                        )
                        continue

                task.finished_ts = time.time()
                logging.error(f"Task {task.task_id} failed:\n{traceback.format_exc()}")
                task.error = str(e)
                task.status = "❌ خطا"
                task.progress = "متوقف شده به دلیل خطا"
                task.is_finished = True
                _record_daily_activity(
                    "task_failed",
                    task_id=task.task_id,
                    queue_type=task.queue_type,
                    title=task.title,
                    error=str(e)[:700],
                )
                if task_notify_completion:
                    name = download_display_name(task)[:200] if task.queue_type == "download" else task.title
                    await self._notify_admins(
                        f"❌ <b>خطا در پردازش!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"🆔 کد: <code>{html.escape(str(task.task_id))}</code>  ▏  ⏱ زمان: <code>{task.elapsed_str}</code>\n"
                        f"⚙️ بخش: <code>{html.escape(task.queue_type.upper())}</code>\n"
                        f"📌 عنوان: <code>{html.escape(str(name))}</code>\n"
                        f"⚠️ جزئیات خطا:\n<code>{html.escape(str(e)[:400])}</code>"
                    )
            finally:
                task.running_asyncio_task = None
                _CURRENT_DOWNLOAD_TASK.reset(download_context_token)
                _CURRENT_AUTOMATION_NOTIFY_COMPLETION.reset(notify_context_token)
                _CURRENT_AUTOMATION_BATCH_ID.reset(batch_context_token)

    async def _worker_supervisor(self, queue_type: str, worker_idx: int):
        while True:
            try:
                await self._worker_loop(queue_type, worker_idx)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Worker %s/%s crashed; restarting in 1 second.", queue_type, worker_idx)
                await asyncio.sleep(1)

    def start_workers(self):
        """استارت تضمینی ورکرهای هر ۴ صف و بیدار کردن فوری تسک‌های در انتظار"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        self._ensure_internal_structures()
        self._workers = [w for w in self._workers if not w.done()]
        self._worker_meta = {w: meta for w, meta in self._worker_meta.items() if not w.done()}

        # اگر از قبلِ Hot-Reload ورکری بدون متادیتا مانده و هیچ تسکی در حال اجرا نیست، آن را پاک کن تا ورکر تمیز ساخته شود
        untracked = [w for w in self._workers if w not in self._worker_meta]
        any_running = any(
            t.running_asyncio_task is not None and not t.running_asyncio_task.done()
            for t in self.tasks.values()
        )
        if untracked and not any_running:
            for w in untracked:
                w.cancel()
            self._workers = [w for w in self._workers if w in self._worker_meta]

        conc = cfg.get("concurrency") or {}

        def _count(key: str, default: int) -> int:
            try:
                return max(1, int(conc.get(key, default)))
            except (TypeError, ValueError):
                return default

        counts = {
            "handbrake": _count("handbrake_workers", 2),
            "mkvtoolnix": _count("mkvtoolnix_workers", 1),
            "ftp_download": _count("ftp_download_workers", 1),
            "download": _count("download_workers", 1),
            "upload": _count("upload_workers", 1),
        }

        for q_type, num in counts.items():
            active = sum(
                1 for w in self._workers
                if self._worker_meta.get(w, (None, None))[0] == q_type and not w.done()
            )
            for idx in range(active + 1, num + 1):
                worker = loop.create_task(self._worker_supervisor(q_type, idx))
                self._workers.append(worker)
                self._worker_meta[worker] = (q_type, idx)
                logging.info("🚀 Started queue worker %s/%s", q_type, idx)

        # بیدار کردن فوری تمام صف‌هایی که تسک منتظر دارند
        self._rebuild_orphaned_pending_lists()
        for q_type in self.QUEUE_TYPES:
            if self.pending_lists.get(q_type):
                self._events[q_type].set()

    def restart_workers_for_hot_reload(self):
        self._ensure_internal_structures()
        any_running = any(
            t.running_asyncio_task is not None and not t.running_asyncio_task.done()
            for t in self.tasks.values()
        )
        if not any_running:
            for worker in self._workers:
                if not worker.done():
                    worker.cancel()
            self._workers.clear()
            self._worker_meta.clear()
            logging.info("🔄 Queue workers restarted cleanly with updated code.")

        self.start_workers()

    def get_queue_summary(self) -> list[QueueTask]:
        # هر بار که کاربر صفحه صف را باز می‌کند، از زنده بودن ورکرها و بیدار بودن صف‌ها مطمئن شو
        self.start_workers()
        return list(self.tasks.values())

    def cancel_task(self, task_id: str) -> bool:
        t = self.tasks.get(task_id)
        if not t:
            return False
        t.is_cancelled = True
        t.awaiting_server_selection = False
        PENDING_SERVER_SELECTIONS.pop(str(task_id), None)
        if t.queue_type in self.pending_lists and task_id in self.pending_lists[t.queue_type]:
            self.pending_lists[t.queue_type].remove(task_id)
        if t.running_asyncio_task and not t.running_asyncio_task.done():
            t.running_asyncio_task.cancel()
        t.status = "🛑 لغو شد"
        t.is_finished = True
        return True

    def remove_task(self, task_id: str) -> bool:
        if task_id in self.tasks:
            t = self.tasks[task_id]
            if t.queue_type in self.pending_lists and task_id in self.pending_lists[t.queue_type]:
                self.pending_lists[t.queue_type].remove(task_id)
            PENDING_SERVER_SELECTIONS.pop(str(task_id), None)
            del self.tasks[task_id]
            return True
        return False

    def clear_finished_tasks(self) -> int:
        to_del = [
            tid for tid, t in self.tasks.items()
            if t.is_finished or any(k in str(t.status) for k in ("تکمیل", "خطا", "لغو"))
        ]
        for tid in to_del:
            del self.tasks[tid]
        return len(to_del)


# حفظ تک‌نمونه (Singleton) هنگام Hot-Reload:
# اگر از قبل queue_engine در حافظه وجود دارد، همان شیء قبلی را نگه دار و فقط کلاسش را به کلاس جدید ارتقا بده!
_prev_mod = sys.modules.get(__name__)
_existing_engine = getattr(_prev_mod, "queue_engine", None) if _prev_mod else None

if _existing_engine is not None:
    _existing_engine.__class__ = QueueManager
    _existing_engine._ensure_internal_structures()
    queue_engine = _existing_engine
else:
    queue_engine = QueueManager()
