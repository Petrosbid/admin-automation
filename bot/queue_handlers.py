import html
import math
import re
from dataclasses import dataclass
from pathlib import Path
from aiogram import Router, F
from aiogram.types import CallbackQuery
from bot.rich_panel import RichPanel, code
from core.queue_manager import queue_engine, QueueTask, download_display_name
from bot.keyboards import queue_management_kb, smart_middle_truncate

router = Router()

PAGE_SIZE = 5  # نمایش ۵ کارت پراسس با جزئیات کامل در هر صفحه

QUEUE_HEADERS = {
    "ftp_download": "📥 دانلود از سرور (FTP)",
    "download": "📥 دانلود",
    "mkvtoolnix": "🎬 سافت‌ساب",
    "handbrake": "🎞 انکود و هاردساب",
    "upload": "☁️ آپلود به سرور",
}


def _make_modern_progress_bar(pct: float, width: int = 12) -> str:
    pct = min(100.0, max(0.0, pct))
    filled = int(round((pct / 100.0) * width))
    bar = "▰" * filled + "▱" * (width - filled)
    return f"[{bar}] {pct:.1f}%"


def _extract_task_paths_info(t: QueueTask) -> dict[str, str]:
    """
    استخراج هوشمند نام فایل، محل دانلود/ذخیره و مسیر مقصد از روی آرگومان‌های واقعی تسک
    """
    info = {
        "file_name": "",
        "dest_dir": "",
        "source_name": "",
    }
    args = t.args or ()

    if t.queue_type in ("download", "ftp_download"):
        # در دانلودها آرگومان‌ها یا (target_link, dest_dir) هستند یا (bot, chat_id, target_link, dest_dir)
        dest_p = None
        for a in args:
            if isinstance(a, Path):
                dest_p = a

        if dest_p:
            info["dest_dir"] = f"{dest_p.parent.name}/{dest_p.name}" if dest_p.parent else dest_p.name
        info["file_name"] = download_display_name(t)

    elif t.queue_type == "mkvtoolnix":
        # آرگومان‌ها: (raw_video, output_file, ...)
        if len(args) >= 2 and isinstance(args[0], Path) and isinstance(args[1], Path):
            info["source_name"] = args[0].name
            info["file_name"] = args[1].name
            info["dest_dir"] = f"{args[1].parent.parent.name}/{args[1].parent.name}"

    elif t.queue_type == "handbrake":
        # یا آرگومان اول HardSubTarget است (در اتوماسیون/انکود) یا (video_path, primary_sub, output_media_path, ...)
        if len(args) >= 1 and hasattr(args[0], "output_file"):
            ht = args[0]
            info["source_name"] = ht.source_video.name
            info["file_name"] = ht.output_file.name
            info["dest_dir"] = f"{ht.output_dir.parent.name}/{ht.output_dir.name}"
        elif len(args) >= 3 and isinstance(args[0], Path) and isinstance(args[2], Path):
            info["source_name"] = args[0].name
            info["file_name"] = args[2].name
            info["dest_dir"] = f"{args[2].parent.parent.name}/{args[2].parent.name}"

    elif t.queue_type == "upload":
        # آرگومان‌ها: (local_target, remote_dir)
        if len(args) >= 1:
            first = args[0]
            if isinstance(first, Path):
                info["file_name"] = first.name
            elif isinstance(first, list) and first:
                info["file_name"] = f"{len(first)} فایل ({Path(first[0]).name[:25]}...)"
        if len(args) >= 2 and isinstance(args[1], str):
            info["dest_dir"] = args[1]

    if not info["file_name"]:
        info["file_name"] = t.title
    return info


def _parse_metrics_by_type(queue_type: str, raw_prog: str) -> dict[str, str]:
    """
    پارس کردن هوشمند رشته پیشرفت (Progress) برای استخراج:
    درصد، مقدار دانلود/آپلود شده، سرعت (Speed / FPS) و زمان باقی‌مانده (ETA)
    """
    res = {
        "pct_float": 0.0,
        "has_pct": False,
        "transferred": "",
        "speed": "",
        "eta": "",
        "extra_note": "",
    }
    clean = str(raw_prog or "").strip()

    # ۱. استخراج درصد
    m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", clean)
    if m_pct:
        res["pct_float"] = float(m_pct.group(1))
        res["has_pct"] = True

    if queue_type in ("download", "ftp_download"):
        # پشتیبانی از خروجی aria2c مثلاً: [#12ab 450MiB/1.2GiB(37%) CN:16 DL:24.5MiB ETA:32s]
        # و خروجی qBittorrent مثلاً: 45.2% | سرعت: 18.4 MB/s | دانلود شده: 512 / 1100 MB
        m_aria_size = re.search(r"(\d+(?:\.\d+)?(?:KiB|MiB|GiB|B|MB|GB)\s*/\s*\d+(?:\.\d+)?(?:KiB|MiB|GiB|B|MB|GB))", clean, re.I)
        m_paren_size = re.search(r"\(([^)]*(?:MB|GB|MiB|GiB)[^)]*)\)", clean, re.I)
        if m_aria_size:
            res["transferred"] = m_aria_size.group(1)
        elif m_paren_size:
            res["transferred"] = m_paren_size.group(1)

        m_dl_speed = re.search(r"(?:DL:|سرعت:\s*)(\d+(?:\.\d+)?\s*(?:KiB|MiB|GiB|KB|MB|GB)(?:/s)?)", clean, re.I)
        if not m_dl_speed:
            m_dl_speed = re.search(r"(\d+(?:\.\d+)?\s*(?:MB/s|KB/s|MiB/s|KiB/s))", clean, re.I)
        if m_dl_speed:
            sp = m_dl_speed.group(1)
            res["speed"] = sp if sp.lower().endswith("/s") else f"{sp}/s"

        m_eta = re.search(r"ETA[:\s]+([0-9hms:]+)", clean, re.I)
        if m_eta:
            res["eta"] = m_eta.group(1)

    elif queue_type == "upload":
        # فرمت ورکر آپلود: 45.2% (210.4/450.0 MB) | 38.5 MB/s | ETA: 00:08
        m_size = re.search(r"\(([\d.]+\s*/\s*[\d.]+\s*MB|[\d.]+\s*MB)\)", clean, re.I)
        if m_size:
            res["transferred"] = m_size.group(1)
        m_sp = re.search(r"([\d.]+\s*MB/s)", clean, re.I)
        if m_sp:
            res["speed"] = m_sp.group(1)
        m_eta = re.search(r"ETA:\s*([0-9:]+)", clean, re.I)
        if m_eta:
            res["eta"] = m_eta.group(1)

    elif queue_type == "handbrake":
        # فرمت خروجی HandBrakeCLI: task 1 of 1, 45.23 % (112.45 fps, avg 98.12 fps, ETA 00h04m12s)
        m_fps = re.search(r"(\d+(?:\.\d+)?\s*fps(?:,\s*avg\s*\d+(?:\.\d+)?\s*fps)?)", clean, re.I)
        if m_fps:
            res["speed"] = m_fps.group(1)
        m_eta = re.search(r"ETA\s+([0-9hms:]+)", clean, re.I)
        if m_eta:
            res["eta"] = m_eta.group(1)

    if not res["has_pct"]:
        res["extra_note"] = clean[:75]

    return res


def _task_card(panel: RichPanel, t: QueueTask, page: int) -> str:
    info = _extract_task_paths_info(t)
    metrics = _parse_metrics_by_type(t.queue_type, t.progress)
    title = QUEUE_HEADERS.get(t.queue_type, t.queue_type.upper())
    status = html.escape(t.status)
    pos, total = queue_engine.get_pending_position(t.task_id)
    if pos:
        status += f" · نوبت {pos} از {total}"

    name = info["file_name"]
    lines = [f"<p><b>{html.escape(title)}</b> · {status}<br>{code(name, 70)}</p>"]
    if not t.is_finished and "اجرا" in t.status:
        if metrics["has_pct"]:
            stats = [code(_make_modern_progress_bar(metrics["pct_float"], 9))]
            if metrics["speed"]:
                stats.append(code(metrics["speed"]))
            if metrics["eta"]:
                stats.append(f'مانده {code(metrics["eta"])}')
            lines.append("<p>" + " · ".join(stats) + "</p>")
        elif metrics["extra_note"]:
            lines.append(f'<p>{html.escape(metrics["extra_note"])}</p>')

    details = []
    if len(name) > 70:
        details.append(f"نام کامل {code(name)}")
    if info["source_name"]:
        details.append(f'ورودی {code(info["source_name"])}')
    if info["dest_dir"]:
        details.append(f'مقصد {code(info["dest_dir"])}')
    if metrics["transferred"]:
        details.append(f'حجم انتقال {code(metrics["transferred"])}')
    if t.queue_type != "download" and isinstance(t.result, list) and t.result:
        details.append(f"اولین خروجی از {len(t.result)} مورد<br>{code(t.result[0], 512)}")
    if t.error:
        details.append(f"خطا {code(t.error, 400)}")

    context = f"#{t.task_id} · "

    def action(label, data, style="link"):
        return panel.button(label, f"{data}:{t.task_id}:{page}", style, context=context)

    if t.is_finished:
        details.append(action("حذف از تاریخچه", "qdel"))
    else:
        if pos and total > 1:
            moves = []
            if pos > 1:
                moves.append(action("اول صف", "qprio:top", "primary"))
                moves.append(action("بالاتر", "qprio:up"))
            if pos < total:
                moves.append(action("پایین‌تر", "qprio:down"))
            lines.append("<tg-button-row>" + "".join(moves) + "</tg-button-row>")
        label = "توقف پردازش" if "اجرا" in t.status else "لغو درخواست"
        details.append(action(label, "qcancel", "danger"))

    summary = f"جزئیات · {code('#' + t.task_id)}"
    if t.started_ts:
        summary += f" · {code(t.elapsed_str)}"
    opened = " open" if t.error else ""
    lines.append(f"<details{opened}><summary>{summary}</summary><p>{'<br>'.join(details)}</p></details>")
    return "".join(lines)


def _sort_tasks_by_priority(tasks: list[QueueTask]) -> list[QueueTask]:
    running = []
    pending = []
    finished = []

    for t in tasks:
        st = str(t.status)
        if "اجرا" in st:
            running.append(t)
        elif "انتظار" in st:
            pending.append(t)
        else:
            finished.append(t)

    # مرتب‌سازی پراسس‌های در انتظار بر اساس ترتیب واقعی آن‌ها در pending_lists
    ordered_pending = []
    seen_p = set()
    for q_type in queue_engine.QUEUE_TYPES:
        for tid in queue_engine.pending_lists.get(q_type, []):
            t_obj = queue_engine.tasks.get(tid)
            if t_obj and "انتظار" in str(t_obj.status):
                ordered_pending.append(t_obj)
                seen_p.add(tid)
    for t_obj in pending:
        if t_obj.task_id not in seen_p:
            ordered_pending.append(t_obj)

    return running + ordered_pending + list(reversed(finished))


@dataclass
class SeriesGroup:
    batch_id: str
    members: list[QueueTask]

    @property
    def is_finished(self):
        return all(t.is_finished for t in self.members)

    @property
    def status(self):
        if not self.is_finished:
            return "در حال اجرا" if any("اجرا" in t.status for t in self.members) else "در انتظار"
        return "خطا/لغو" if any(t.error or t.is_cancelled for t in self.members) else "تکمیل شد"

    def card(self, panel: RichPanel, page: int) -> str:
        tasks = self.members
        dest = next((p for t in tasks if t.queue_type == "download"
                     for p in t.args if isinstance(p, Path)), None)
        name = "/".join(dest.parts[-3:]) if dest else _extract_task_paths_info(tasks[0])["dest_dir"]
        counts = []
        for kind, label in QUEUE_HEADERS.items():
            subset = [t for t in tasks if t.queue_type == kind]
            if subset:
                done = sum("تکمیل" in t.status for t in subset)
                counts.append(f"{label} {done}/{len(subset)}")
        finished = sum(t.is_finished for t in tasks)
        errors = sum(bool(t.error or t.is_cancelled) for t in tasks)
        progress = f"{finished} از {len(tasks)} پایان یافته"
        if not self.is_finished:
            percent = sum(100 if t.is_finished else _parse_metrics_by_type(t.queue_type, t.progress)["pct_float"]
                          for t in tasks) / len(tasks)
            progress += f" · {code(_make_modern_progress_bar(percent, 8))}"
        if errors:
            progress += f" · <mark>{errors} خطا یا لغو</mark>"
        action, label = ("qdelgroup", "حذف از تاریخچه") if self.is_finished else ("qstopgroup", "لغو کل دسته")
        context = f"{self.batch_id} · "
        view = panel.button("مشاهدهٔ پردازش‌ها", f"qgroup:{self.batch_id}:0", "primary", context=context)
        manage = panel.button(label, f"{action}:{self.batch_id}:{page}", "danger", context=context)
        return (
            f"<p><b>📦 دستهٔ سریال</b> · {self.status}<br>{code(name or tasks[0].title, 80)}</p>"
            f"<p>{progress}<br>{view}</p>"
            f"<details><summary>جزئیات دسته · {code(self.batch_id)}</summary>"
            f"<p>{'<br>'.join(counts)}<br>{manage}</p></details>"
        )


def _group_series_queue(tasks):
    rows = []
    groups = {}
    for task in tasks:
        token = getattr(task, "batch_id", None)
        if not token or not token.startswith("series-"):
            rows.append(task)
            continue
        if token not in groups:
            groups[token] = SeriesGroup(token, [])
            rows.append(groups[token])
        groups[token].members.append(task)
    return rows


def _extract_page_from_call(data: str) -> int:
    parts = data.split(":")
    for p in reversed(parts):
        if p.isdigit():
            return int(p)
    return 0


async def _render_queue_message(call: CallbackQuery, page: int = 0, notice: str = "", batch_id=None):
    await call.answer(notice or None)
    all_tasks = queue_engine.get_queue_summary()
    panel = RichPanel()
    if not all_tasks:
        download = panel.button("شروع دانلود", "menu:direct_dl", "primary")
        return await panel.show(call, f"<h2>صف پردازش</h2><p>صف خالی است. {download}</p>",
                                queue_management_kb([]))

    sorted_tasks = _sort_tasks_by_priority(all_tasks)
    members = [t for t in sorted_tasks if t.batch_id == batch_id] if batch_id else []
    if not members:
        batch_id = None
    all_tasks = members or _group_series_queue(sorted_tasks)
    running_count = sum(1 for t in all_tasks if "اجرا" in str(t.status))
    pending_count = sum(1 for t in all_tasks if "انتظار" in str(t.status))
    done_count = sum(1 for t in all_tasks if "تکمیل" in str(t.status))
    err_count = sum(1 for t in all_tasks if any(k in str(t.status) for k in ("خطا", "لغو")))

    total_tasks = len(all_tasks)
    total_pages = max(1, math.ceil(total_tasks / PAGE_SIZE))

    page = max(0, min(page, total_pages - 1))
    start_idx = page * PAGE_SIZE
    end_idx = start_idx + PAGE_SIZE
    page_tasks = all_tasks[start_idx:end_idx]

    heading = "پردازش‌های دسته" if batch_id else "صف پردازش"
    summary = (
        f"<h2>{heading}</h2>"
        "<table compact striped><tr><th>اجرا</th><th>انتظار</th><th>تکمیل</th><th>خطا / لغو</th></tr>"
        f"<tr><td>{running_count}</td><td>{pending_count}</td><td>{done_count}</td><td>{err_count}</td></tr></table>"
    )
    cards = [
        t.card(panel, page) if isinstance(t, SeriesGroup) else _task_card(panel, t, page)
        for t in page_tasks
    ]
    content = summary + "<hr/>".join(cards) + f"<footer>صفحه {page + 1} از {total_pages}</footer>"
    kb = queue_management_kb(page_tasks, page=page, total_pages=total_pages, batch_id=batch_id)
    await panel.show(call, content, kb)


@router.callback_query(F.data == "menu:queues")
async def cb_show_queues(call: CallbackQuery):
    await _render_queue_message(call, page=0)


@router.callback_query(F.data.startswith("qpage:"))
async def cb_change_queue_page(call: CallbackQuery):
    page = int(call.data.split(":")[1])
    await _render_queue_message(call, page=page)


@router.callback_query(F.data == "qnoop")
async def cb_queue_noop(call: CallbackQuery):
    await call.answer()


@router.callback_query(F.data.startswith("qgroup:series-"))
async def cb_queue_group(call: CallbackQuery):
    _, token, page = call.data.split(":")
    await _render_queue_message(call, int(page), batch_id=token)


@router.callback_query(F.data.startswith(("qstopgroup:series-", "qdelgroup:series-")))
async def cb_manage_group(call: CallbackQuery):
    action, token, page = call.data.split(":")
    members = [t for t in queue_engine.tasks.values() if t.batch_id == token]
    if action == "qstopgroup":
        count = sum(queue_engine.cancel_task(t.task_id) for t in members if not t.is_finished)
        notice = f"{count} پردازش لغو شد."
    else:
        count = sum(queue_engine.remove_task(t.task_id) for t in members if t.is_finished)
        notice = f"{count} پردازش از تاریخچه حذف شد."
    await _render_queue_message(call, int(page), notice)


@router.callback_query(F.data.startswith("qact:clear_finished"))
async def cb_clear_finished_tasks(call: CallbackQuery):
    page = _extract_page_from_call(call.data)
    removed_count = queue_engine.clear_finished_tasks()
    await _render_queue_message(call, page, f"{removed_count} مورد از تاریخچه حذف شد.")


@router.callback_query(F.data.startswith("qdel:"))
async def cb_delete_single_task(call: CallbackQuery):
    parts = call.data.split(":")
    task_id = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    task = queue_engine.tasks.get(task_id)
    removed = task and task.is_finished and queue_engine.remove_task(task_id)
    await _render_queue_message(call, page, "از تاریخچه حذف شد." if removed else "این مورد قابل حذف نیست.",
                                batch_id=_detail_batch(task))


def _detail_batch(task):
    token = getattr(task, "batch_id", None)
    return token if token and token.startswith("series-") else None


@router.callback_query(F.data.startswith("qcancel:"))
async def cb_cancel_and_remove_task(call: CallbackQuery):
    parts = call.data.split(":")
    task_id = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    task = queue_engine.tasks.get(task_id)
    if task and not task.is_finished and queue_engine.cancel_task(task_id):
        queue_engine.remove_task(task_id)
        notice = "درخواست لغو ثبت شد."
    else:
        notice = "این پردازش دیگر فعال نیست."
    await _render_queue_message(call, page, notice, batch_id=_detail_batch(task))


@router.callback_query(F.data.startswith("qprio:"))
async def cb_change_task_priority(call: CallbackQuery):
    parts = call.data.split(":")
    direction = parts[1]   # 'up' | 'down' | 'top'
    task_id = parts[2]
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

    moved = queue_engine.move_pending_task(task_id, direction)
    if moved:
        pos, total_p = queue_engine.get_pending_position(task_id)
        notice = f"جایگاه جدید {pos} از {total_p}"
    else:
        notice = "جابجایی در این جهت ممکن نیست."
    await _render_queue_message(call, page, notice, batch_id=_detail_batch(queue_engine.tasks.get(task_id)))
