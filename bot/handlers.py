import asyncio
import html
import uuid
import math
import re
import shutil
from pathlib import Path
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart, Command
from bot.rich_panel import RichPanel, code, location
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config_loader import cfg
from core.batch_rename import rename_files_to
from core.file_names import safe_basename
from core.queue_manager import queue_engine
from services.downloader_service import DownloaderService
from services.subtitle_service import SubtitleService
from services.cuteftp_service import CuteFTPService
from services.monitor_service import monitor_service
from services.automation_service import AutomationService
from bot.keyboards import (
    BROWSER_PAGE_SIZE, main_menu_kb, monitor_menu_kb,
    folder_structure_choice_kb, target_folders_kb,
    file_browser_kb, cuteftp_destination_kb, smart_middle_truncate
)

router = Router()
navigation_router = Router()

class MainStates(StatesGroup):
    waiting_new_folder_name = State()
    waiting_new_folder_type = State()
    waiting_target_folder_sub_file = State()
    waiting_custom_cuteftp_path = State()
    waiting_new_fav_cuteftp_path = State()
    waiting_batch_rename_pattern = State()
    waiting_rename_dir = State()


def is_admin(user_id: int) -> bool:
    return user_id in cfg.get("telegram", "admin_ids", [])


def _natural_sort_key(path_str: str) -> list:
    name = Path(path_str).name.lower()
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def _build_renamed_filename(pattern: str, orig_path: Path, index_1based: int, total_count: int) -> str:
    orig_ext = orig_path.suffix
    clean_pat = re.sub(r'[<>:"/\\|?]', "", pattern).strip()

    if orig_ext and clean_pat.lower().endswith(orig_ext.lower()):
        stem_pat = clean_pat[:-len(orig_ext)]
    else:
        stem_pat = clean_pat

    num_str = f"{index_1based:02d}"

    if "*" in stem_pat:
        final_stem = stem_pat.replace("*", num_str)
    elif total_count > 1:
        final_stem = f"{stem_pat}{num_str}"
    else:
        final_stem = stem_pat

    return f"{final_stem}{orig_ext}"


def _home_text() -> str:
    brand = cfg.get("branding", "global_title_and_track_name") or ""
    tasks = queue_engine.tasks.values()
    running = sum(task.running_asyncio_task is not None and not task.is_finished for task in tasks)
    waiting = sum(not task.is_finished for task in tasks) - running
    return (
        f"🎬 <b>پنل مدیریت رسانه</b>\n{html.escape(str(brand))}\n\n"
        f"در حال پردازش  <b>{running}</b>     در انتظار  <b>{waiting}</b>"
    )


@navigation_router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(_home_text(), reply_markup=main_menu_kb(), parse_mode="HTML")


@router.callback_query(F.data == "menu:home")
async def cb_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.edit_text(_home_text(), reply_markup=main_menu_kb(), parse_mode="HTML")


@router.callback_query(F.data == "menu:reload_cfg")
async def cb_reload_cfg(call: CallbackQuery):
    cfg.reload()
    await call.answer("✅ فایل config.yaml با موفقیت بازخوانی شد!", show_alert=True)


# ==================== بخش مانیتورینگ ۵ دقیقه‌ای سایت‌ها ====================
async def _show_monitor(call: CallbackQuery, *, counts: dict[str, int] | None = None, notice: str = ""):
    panel = RichPanel()
    enabled = bool(cfg.get("monitor", "enabled", True))
    sites = monitor_service.get_all_sites_config()
    active = sum(site["enabled"] for site in sites.values())
    try:
        seconds = int(cfg.get("monitor", "interval_seconds", 300) or 300)
    except (TypeError, ValueError):
        seconds = 300
    minutes, seconds = divmod(max(60, min(seconds, 86400)), 60)
    interval = f"{minutes} دقیقه" + (f" و {seconds} ثانیه" if seconds else "")
    status = "فعال" if enabled else "متوقف"
    content = [
        "<h2>پایش سایت‌ها</h2>",
        f"<p>پایش خودکار <b>{status}</b> · هر {interval}<br>{active} از {len(sites)} سایت فعال</p>",
    ]
    if notice:
        content.append(f"<blockquote>{html.escape(notice[:1400]).replace(chr(10), '<br>')}</blockquote>")
    if counts is not None:
        content.append(f"<p>نتیجهٔ بررسی فوری · <mark>{sum(counts.values())} پست جدید</mark></p>")
    column = "<th>جدید</th>" if counts is not None else ""
    content.append(f"<table compact striped><tr><th>سایت</th><th>وضعیت</th>{column}</tr>")
    urls = []
    for key, site in sites.items():
        link = panel.button(site["title"], f"mon:latest:{key}")
        state = "فعال" if site["enabled"] else "خاموش"
        result = ""
        if counts is not None:
            count = counts.get(key, 0) if site["enabled"] else "—"
            result = f"<td>{count}</td>"
        content.append(f"<tr><td>{link}</td><td>{state}</td>{result}</tr>")
        urls.append(f'{html.escape(site["title"])} · {code(site["url"], 400)}')
    content.append("</table><footer>برای دریافت ۴ پست آخر، نام سایت را بزنید.</footer>")
    content.append(f"<details><summary>نشانی سایت‌ها</summary><p>{'<br>'.join(urls)}</p></details>")
    await panel.show(call, "".join(content), monitor_menu_kb(enabled))


@router.callback_query(F.data == "menu:monitor")
async def cb_monitor_menu(call: CallbackQuery):
    await call.answer()
    await _show_monitor(call)


@router.callback_query(F.data == "mon:toggle")
async def cb_monitor_toggle(call: CallbackQuery):
    current = bool(cfg.get("monitor", "enabled", True))
    cfg.set_value("monitor", "enabled", not current)
    await call.answer("پایش متوقف شد." if current else "پایش فعال شد.")
    await _show_monitor(call)


@router.message(Command("monitor_browser"))
async def cmd_monitor_browser(message: Message):
    """Launch headed Playwright Chromium for enabled HTML monitor sites."""
    if not message.from_user or not is_admin(message.from_user.id):
        return
    wait = await message.answer("در حال راه‌اندازی Chromium با Playwright...")
    try:
        result = await monitor_service.open_captcha_tabs_for_admin()
        await wait.edit_text(result, disable_web_page_preview=True)
    except Exception as exc:
        import logging
        logging.exception("Manual monitor browser launch failed")
        await wait.edit_text(
            "راه‌اندازی مرورگر ناموفق بود:\n" + str(exc)[:1200],
            disable_web_page_preview=True,
        )


@router.callback_query(F.data == "mon:open_captcha")
async def cb_monitor_open_captcha(call: CallbackQuery):
    await call.answer()
    await call.message.edit_text("در حال باز کردن مرورگر روی سرور…")
    msg = await monitor_service.open_captcha_tabs_for_admin()
    await _show_monitor(call, notice=msg)


@router.callback_query(F.data == "mon:check_now")
async def cb_monitor_check_now(call: CallbackQuery):
    await call.answer()
    await call.message.edit_text("در حال بررسی سایت‌های فعال…")
    counts = await monitor_service.check_all_sites_once(call.bot, notify_on_first_seed=True)
    await _show_monitor(call, counts=counts)


@router.callback_query(F.data.startswith("mon:latest:"))
async def cb_monitor_latest_site(call: CallbackQuery):
    site_key = call.data.split(":")[2]
    site = monitor_service.get_all_sites_config().get(site_key)
    if not site:
        return await call.answer("سایت پیدا نشد.")
    await call.answer()
    title = site["title"]
    await call.message.edit_text(f"در حال دریافت پست‌های {title}…")
    try:
        posts = await monitor_service.fetch_site_posts(site_key, bot=call.bot)
        for post in posts[:4]:
            await monitor_service.send_post_notification(call.bot, post)
        notice = f"{len(posts[:4])} پست از {title} ارسال شد." if posts else f"پستی در {title} پیدا نشد."
    except Exception as exc:
        await monitor_service.send_error_notification(call.bot, site_key, str(exc), force=True)
        notice = f"دریافت پست‌های {title} ناموفق بود. {exc}"
    await _show_monitor(call, notice=notice)


# ==================== ساخت پوشه جدید در Workspace ====================
@router.callback_query(F.data == "menu:create_folder")
async def cb_create_folder_menu(call: CallbackQuery, state: FSMContext):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    AutomationService.ensure_workspace_root_categories()
    await state.update_data(mkdir_parent=str(workspace))
    await state.set_state(MainStates.waiting_new_folder_name)
    await call.message.edit_text(
        f"📁 **ساخت پوشه جدید در Workspace**\n"
        f"مسیر پایه: `{workspace}`\n\n"
        "✏️ لطفاً **نام فیلم، سریال یا انیمه** را ارسال کنید:",
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "fact:mkdir_here")
async def cb_mkdir_in_current_dir(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    parent_dir = data.get("current_dir", cfg.get("paths", "workspace_dir"))
    await state.update_data(mkdir_parent=parent_dir)
    await state.set_state(MainStates.waiting_new_folder_name)
    await call.message.edit_text(
        f"📁 **ساخت پوشه جدید در مسیر:**\n`{parent_dir}`\n\n"
        "✏️ لطفاً **نام پوشه جدید** را ارسال کنید:",
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("qmkdir:"))
async def cb_quick_mkdir_from_monitor(call: CallbackQuery, state: FSMContext):
    folder_title = call.data.split(":", 1)[1]
    folders = DownloaderService.create_movie_folders(folder_title)
    await state.update_data(target_sub_dir=str(folders["sub"]), target_base_dir=str(folders["base"]), current_dir=str(folders["base"]))

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="📥 آپلود زیرنویس / ZIP / RAR در همین پوشه", callback_data="qsub:now"))
    kb.row(InlineKeyboardButton(text="📂 باز کردن در فایل‌منیجر", callback_data="menu:file_mgr"))
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))

    await call.message.answer(
        f"✅ پوشه `{folders['base'].name}` در Workspace ساخته شد!\n\n"
        f"📂 مسیر: `{folders['base']}`",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )
    await call.answer("پوشه ساخته شد!")


@router.message(MainStates.waiting_new_folder_name)
async def handle_new_folder_name(message: Message, state: FSMContext):
    raw_name = (message.text or "").strip()
    safe_name = re.sub(r'[<>:"/\\|?*]', "", raw_name).strip().replace(" ", ".")
    safe_name = safe_basename(safe_name.replace("_", "."))
    if not safe_name:
        return await message.answer("⚠️ نام پوشه معتبر نیست. دوباره ارسال کنید:")

    await state.update_data(new_folder_name=safe_name)
    await state.set_state(MainStates.waiting_new_folder_type)
    await message.answer(
        f"📁 نام پوشه: `{safe_name}`\n"
        "نوع ساختار پوشه را انتخاب کنید:",
        reply_markup=folder_structure_choice_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(MainStates.waiting_new_folder_type, F.data.startswith("mktype:"))
async def cb_create_folder_finalize(call: CallbackQuery, state: FSMContext):
    mk_type = call.data.split(":")[1]
    data = await state.get_data()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent_dir = Path(data.get("mkdir_parent", str(workspace))).resolve()
    folder_name = data["new_folder_name"].replace("_", ".")

    cats = AutomationService.ensure_workspace_root_categories()
    extra_structure_info = ""

    if mk_type in ("movie", "standard"):
        base_parent = cats["Movies"] if parent_dir == workspace else parent_dir
        new_dir = base_parent / folder_name
        AutomationService.create_movie_structure(new_dir)
        sub_target = new_dir / "srt"
        desc = "در شاخه `Movies` با ساختار استاندارد فیلم (`SoftSub`, `Hardsub`, `srt`)"
    elif mk_type in ("series", "anime"):
        is_anime = mk_type == "anime"
        cat_key = "Anime" if is_anime else "Series"
        base_parent = cats[cat_key] if parent_dir == workspace else parent_dir

        if AutomationService.SEASON_DIR_REGEX.match(folder_name):
            # اگر از داخل فصل یا یکی از زیرپوشه‌های آن فصل جدیدی ساخته شود،
            # فصل جدید باید کنار فصل فعلی ساخته شود، نه داخل آن.
            show_dir = base_parent
            for ancestor in (parent_dir, parent_dir.parent, parent_dir.parent.parent):
                if ancestor and AutomationService.SEASON_DIR_REGEX.match(ancestor.name):
                    show_dir = ancestor.parent
                    break
            new_dir = show_dir / folder_name
        else:
            show_dir = base_parent / folder_name
            new_dir = show_dir / "S01"

        await AutomationService.create_season_structure_from_server(
            new_dir,
            category=cat_key,
        )
        sub_target = new_dir / "srt" if is_anime else new_dir / "srt" / "FA"
        desc = f"در شاخه `{cat_key}`؛ پوشه‌های کیفیت از مسیر متناظر سرور همگام شدند"

        synced_quality_dirs = sorted(
            p.name for p in new_dir.iterdir()
            if p.is_dir() and p.name.casefold() != "srt"
        )
        if synced_quality_dirs:
            extra_structure_info = (
                "🗂 **پوشه‌های کیفیت همگام‌شده:**\n"
                + "\n".join(f"• `{name}`" for name in synced_quality_dirs)
                + "\n\n"
            )
        else:
            extra_structure_info = (
                "ℹ️ در مسیر متناظر سرور پوشه کیفیتی برای همگام‌سازی پیدا نشد "
                "یا دسترسی FTP در دسترس نبود؛ پوشه‌های زیرنویس ساخته شدند.\n\n"
            )
    else:
        new_dir = parent_dir / folder_name
        new_dir.mkdir(parents=True, exist_ok=True)
        sub_target = new_dir
        desc = "به صورت پوشه ساده"

    await state.clear()
    await state.update_data(target_sub_dir=str(sub_target), current_dir=str(new_dir))

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🚀 اجرای اتوماسیون هوشمند در این پوشه", callback_data="fact:run_smart_auto_here"))
    kb.row(InlineKeyboardButton(text="📥 آپلود زیرنویس / ZIP / RAR در این پوشه", callback_data="qsub:now"))
    kb.row(InlineKeyboardButton(text="📂 مشاهده پوشه در فایل‌منیجر", callback_data="menu:file_mgr"))
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))

    await call.message.edit_text(
        f"✅ پوشه جدید {desc} ساخته شد!\n\n"
        f"📂 مسیر محلی:\n`{new_dir}`\n"
        f"{extra_structure_info}"
        f"☁️ مسیر معادل در هاست دانلود:\n`{AutomationService.compute_server_remote_dir_for_local_path(new_dir)}`",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


# ==================== آپلود زیرنویس یا فایل فشرده در پوشه هدف (مجهز به صفحه‌بندی) ====================
async def _render_target_sub_folders_page(call: CallbackQuery, state: FSMContext, page: int = 0):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    folders = DownloaderService.list_workspace_folders()
    if not folders:
        return await call.answer("⚠️ هنوز هیچ پوشه‌ای در Workspace وجود ندارد!", show_alert=True)

    total_folders = len(folders)
    total_pages = max(1, math.ceil(total_folders / BROWSER_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * BROWSER_PAGE_SIZE
    end_idx = start_idx + BROWSER_PAGE_SIZE

    await state.update_data(available_target_folders=[str(f) for f in folders], tsub_page=page)
    full_list_text = "\n".join([
        f"`[{i+1}]` 📁 `{folders[i].name}`"
        for i in range(start_idx, min(end_idx, total_folders))
    ])
    page_badge = f" (صفحه {page + 1} از {total_pages})" if total_pages > 1 else ""

    await call.message.edit_text(
        f"📥 **آپلود زیرنویس یا فایل فشرده در پوشه هدف{page_badge}**\n\n"
        "📋 **نام کامل پوشه‌های این صفحه:**\n"
        f"{full_list_text}\n\n"
        "پوشه مورد نظر را بر اساس شماره انتخاب کنید:",
        reply_markup=target_folders_kb(folders, workspace, page=page),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "menu:upload_sub_target")
async def cb_upload_sub_select_folder(call: CallbackQuery, state: FSMContext):
    await _render_target_sub_folders_page(call, state, page=0)


@router.callback_query(F.data.startswith("tsubpage:"))
async def cb_upload_sub_change_page(call: CallbackQuery, state: FSMContext):
    page = int(call.data.split(":")[1])
    await _render_target_sub_folders_page(call, state, page=page)


@router.callback_query(F.data.startswith("tsubdir:"))
async def cb_target_folder_chosen(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[1])
    data = await state.get_data()
    chosen_folder = Path(data["available_target_folders"][idx])

    dest_dir = (chosen_folder / "srt") if (chosen_folder / "srt").exists() else (
        (chosen_folder / "sub") if (chosen_folder / "sub").exists() else chosen_folder
    )
    await state.update_data(target_sub_dir=str(dest_dir))
    await state.set_state(MainStates.waiting_target_folder_sub_file)
    await call.message.edit_text(
        f"📂 پوشه هدف انتخاب شد:\n`{dest_dir}`\n\n"
        "📎 لطفاً **فایل زیرنویس (`.srt` / `.ass`) یا فایل فشرده (`.zip` / `.rar` / `.7z`)** را ارسال کنید\n"
        "*(فایل‌های فشرده به صورت خودکار در همین پوشه اکسترکت می‌شوند)*:",
        parse_mode="Markdown"
    )


@router.callback_query(F.data.in_({"fact:upload_sub_here", "qsub:now"}))
async def cb_upload_sub_in_active_dir(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if call.data == "qsub:now" and data.get("target_sub_dir"):
        dest_dir = Path(data["target_sub_dir"])
    else:
        curr = Path(data.get("current_dir", cfg.get("paths", "workspace_dir")))
        dest_dir = (curr / "srt") if (curr / "srt").exists() else curr

    await state.update_data(target_sub_dir=str(dest_dir))
    await state.set_state(MainStates.waiting_target_folder_sub_file)
    await call.message.edit_text(
        f"📂 مسیر ذخیره زیرنویس:\n`{dest_dir}`\n\n"
        "📎 لطفاً **فایل زیرنویس (`.srt` / `.ass`) یا فایل فشرده (`.zip` / `.rar` / `.7z`)** را ارسال کنید:",
        parse_mode="Markdown"
    )


@router.message(MainStates.waiting_target_folder_sub_file, F.document)
async def handle_target_folder_sub_file(message: Message, state: FSMContext):
    data = await state.get_data()
    dest_dir = Path(data["target_sub_dir"])
    dest_dir.mkdir(parents=True, exist_ok=True)

    file_name = safe_basename(message.document.file_name, "subtitle.srt")
    if Path(file_name).suffix.lower() not in SubtitleService.SUB_EXTENSIONS | SubtitleService.ARCHIVE_EXTENSIONS:
        return await message.answer("فایل زیرنویس یا آرشیو زیرنویس را بفرستید.")
    dest_path = dest_dir / file_name
    await message.bot.download(message.document, destination=dest_path)

    extracted_msg = ""
    if dest_path.suffix.lower() in SubtitleService.ARCHIVE_EXTENSIONS:
        try:
            extracted_files = await asyncio.to_thread(
                SubtitleService.extract_archive, dest_path, dest_dir, True
            )
            ext_names = "\n".join([f"• `{p.name}`" for p in extracted_files[:15]])
            extracted_msg = f"📦 فایل فشرده (`{file_name}`) با موفقیت اکسترکت شد (`{len(extracted_files)}` فایل):\n{ext_names}"
        except Exception as e:
            extracted_msg = f"❌ خطا در اکسترکت فایل فشرده:\n`{e}`"
    else:
        if dest_path.suffix.lower() == ".srt":
            SubtitleService.normalize_srt_utf8(dest_path)
        extracted_msg = f"✅ زیرنویس `{file_name}` با موفقیت در پوشه هدف ذخیره شد!"

    await state.clear()
    await state.update_data(target_sub_dir=str(dest_dir), current_dir=str(dest_dir))

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="➕ آپلود یک فایل دیگر در همین پوشه", callback_data="qsub:now"))
    kb.row(InlineKeyboardButton(text="📂 مشاهده در فایل‌منیجر", callback_data="menu:file_mgr"))
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))

    await message.answer(
        f"{extracted_msg}\n\n📂 مسیر پوشه:\n`{dest_dir}`",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


# ==================== ۵. فایل‌منیجر سرور (مجهز به صفحه‌بندی کامل) ====================
async def render_directory(
    call_or_msg: CallbackQuery | Message,
    state: FSMContext,
    current_dir: Path,
    page: int = 0
):
    root_dir = Path(cfg.get("paths", "workspace_dir")).resolve()
    AutomationService.ensure_workspace_root_categories()
    current_dir = current_dir.resolve()
    if not current_dir.is_relative_to(root_dir) or not current_dir.is_dir():
        current_dir = root_dir
    items = sorted(
        [p for p in current_dir.iterdir() if p.name != "browser_profile" and not p.name.startswith("_") and p.resolve().is_relative_to(root_dir)],
        key=lambda p: (not p.is_dir(), p.name.lower())
    )

    total_items = len(items)
    total_pages = max(1, math.ceil(total_items / BROWSER_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * BROWSER_PAGE_SIZE
    end_idx = start_idx + BROWSER_PAGE_SIZE

    data = await state.get_data()
    selected_files = {
        p for p in data.get("fm_selected_files", [])
        if Path(p).is_relative_to(root_dir) and Path(p).is_file()
    }

    await state.update_data(
        current_dir=str(current_dir),
        dir_items=[str(p.resolve()) for p in items],
        fm_selected_files=list(selected_files),
        fm_page=page,
        delete_token=None,
    )
    is_root = (current_dir == root_dir)

    panel = RichPanel()
    names = []
    for idx, item in enumerate(items[start_idx:end_idx], start=start_idx):
        title = smart_middle_truncate(item.name, 72)
        if item.is_dir():
            names.append(panel.button(f"📁 {title}", f"fitem:{idx}"))
            continue
        try:
            size = item.stat().st_size
        except FileNotFoundError:
            continue
        size_label = f"{size / 1024:.1f} KB" if size < 1024 ** 2 else f"{size / 1024 ** 2:.1f} MB"
        selected = str(item.resolve()) in selected_files
        label = f"{'✅' if selected else '⬜'} {title}"
        names.append(panel.button(label, f"fitem:{idx}") + f" · {code(size_label)}")

    content = ["<h2>مدیریت فایل‌ها</h2>", location(current_dir, root_dir)]
    if selected_files:
        selected = sorted(selected_files, key=_natural_sort_key)
        preview = [code(Path(p).relative_to(root_dir), 90) for p in selected[:8]]
        if len(selected) > 8:
            preview.append(f"و {len(selected) - 8} فایل دیگر")
        content.append(
            f"<details><summary><mark>{len(selected)} فایل انتخاب‌شده</mark> · مرور انتخاب‌ها</summary>"
            f"<p>{'<br>'.join(preview)}</p></details>"
        )
    if names:
        content.append(f"<p>{total_items} مورد · صفحه {page + 1} از {total_pages}</p>")
        content.append("<p>" + "<br>".join(names) + "</p>")
    else:
        content.append("<p>این پوشه خالی است.</p>")

    tools = []
    if not is_root:
        tools.extend([
            panel.button("اجرای اتوماسیون", "fact:run_smart_auto_here"),
            panel.button("آپلود هوشمند یک قسمت", "fact:smart_ep_upload"),
        ])
    tools.extend([
        panel.button("ارسال زیرنویس یا فایل فشرده", "fact:upload_sub_here"),
        panel.button("آپلود کل پوشه", "fact:upload_current_dir"),
    ])
    if not is_root:
        tools.extend([
            panel.button("تغییر نام پوشه", "fact:rename_dir"),
            panel.button("حذف پوشه", "fact:delete_dir", "danger"),
        ])
    content.append(
        "<details><summary>ابزارهای پوشه · آپلود و مدیریت</summary>"
        f"<p>{'<br>'.join(tools)}</p></details>"
    )
    if names and not selected_files:
        content.append("<footer>برای باز کردن پوشه یا انتخاب فایل، نام آن را بزنید.</footer>")
    kb = file_browser_kb(items, is_root, selected_files, page=page)
    await panel.show(call_or_msg, "".join(content), kb)


@router.callback_query(F.data == "menu:file_mgr")
async def cb_file_mgr(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.set_state(None)
    data = await state.get_data()
    start_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir")))
    if not start_dir.exists():
        start_dir = Path(cfg.get("paths", "workspace_dir"))
    await render_directory(call, state, start_dir, page=0)


@router.callback_query(F.data.startswith("fpage:"))
async def cb_file_mgr_change_page(call: CallbackQuery, state: FSMContext):
    await call.answer()
    page = int(call.data.split(":")[1])
    data = await state.get_data()
    curr = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await render_directory(call, state, curr, page=page)


@router.callback_query(F.data == "fnav:up")
async def cb_file_up(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    curr = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()
    root_dir = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent = curr.parent if curr != root_dir else root_dir
    await render_directory(call, state, parent, page=0)


@router.callback_query(F.data.startswith("fitem:"))
async def cb_file_item(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[1])
    data = await state.get_data()
    dir_items = data.get("dir_items", [])
    if not 0 <= idx < len(dir_items):
        return await call.answer("⚠️ آیتم یافت نشد.")

    await call.answer()
    selected_path = Path(dir_items[idx]).resolve()

    if selected_path.is_dir():
        return await render_directory(call, state, selected_path, page=0)

    selected_files = set(data.get("fm_selected_files", []))
    f_str = str(selected_path)
    if f_str in selected_files:
        selected_files.remove(f_str)
    else:
        selected_files.add(f_str)

    await state.update_data(
        fm_selected_files=list(selected_files),
        selected_video=f_str,
        target_videos=sorted(list(selected_files), key=_natural_sort_key)
    )
    curr = Path(data.get("current_dir", cfg.get("paths", "workspace_dir")))
    await render_directory(call, state, curr, page=data.get("fm_page", 0))


@router.callback_query(F.data == "fact:select_all_files")
async def cb_select_all_files_in_dir(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    dir_items = [Path(p).resolve() for p in data.get("dir_items", [])]
    files_in_dir = [str(p) for p in dir_items if p.is_file()]
    selected_files = set(data.get("fm_selected_files", []))

    if files_in_dir and all(f in selected_files for f in files_in_dir):
        for f in files_in_dir:
            selected_files.discard(f)
    else:
        for f in files_in_dir:
            selected_files.add(f)

    await state.update_data(fm_selected_files=list(selected_files))
    curr = Path(data.get("current_dir", cfg.get("paths", "workspace_dir")))
    await render_directory(call, state, curr, page=data.get("fm_page", 0))


@router.callback_query(F.data == "fact:clear_selection")
async def cb_clear_file_selection(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.update_data(fm_selected_files=[])
    data = await state.get_data()
    curr = Path(data.get("current_dir", cfg.get("paths", "workspace_dir")))
    await render_directory(call, state, curr, page=data.get("fm_page", 0))


@router.callback_query(F.data == "fact:extract_zip")
async def cb_extract_selected_zip_files(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sel_files = sorted(data.get("fm_selected_files", []), key=_natural_sort_key)
    if not sel_files and data.get("selected_video"):
        sel_files = [data["selected_video"]]

    archive_targets = [
        Path(p) for p in sel_files
        if Path(p).exists() and Path(p).suffix.lower() in SubtitleService.ARCHIVE_EXTENSIONS
    ]
    if not archive_targets:
        return await call.answer("⚠️ هیچ فایل فشرده‌ای (.zip / .rar / .7z) در انتخاب‌های شما وجود ندارد!", show_alert=True)

    await call.answer("⏳ در حال اکسترکت فایل‌های فشرده...")
    extracted_all: list[Path] = []
    errors: list[str] = []

    for arch_p in archive_targets:
        try:
            out_files = await asyncio.to_thread(
                SubtitleService.extract_archive,
                arch_p,
                arch_p.parent,
                False,
                False
            )
            extracted_all.extend(out_files)
        except Exception as e:
            errors.append(f"{arch_p.name}: {e}")

    await state.update_data(fm_selected_files=[])
    curr_dir = Path(data.get("current_dir", archive_targets[0].parent))

    if errors:
        await call.message.answer(
            "⚠️ **خطا در اکسترکت برخی فایل‌ها:**\n" + "\n".join([f"• `{err}`" for err in errors]),
            parse_mode="Markdown"
        )
    else:
        names_preview = "\n".join([f"• `{p.name}`" for p in extracted_all[:15]])
        await call.message.answer(
            f"📦 **اکسترکت با موفقیت انجام شد!**\n"
            f"تعداد `{len(extracted_all)}` فایل در مسیر `{curr_dir.name}` استخراج گردید:\n{names_preview}",
            parse_mode="Markdown"
        )

    await render_directory(call, state, curr_dir, page=data.get("fm_page", 0))


@router.callback_query(F.data.in_({"fact:batch_rename", "vact:rename_file"}))
async def cb_batch_rename_start(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sel_files = sorted(data.get("fm_selected_files", []), key=_natural_sort_key)
    if not sel_files and data.get("selected_video"):
        sel_files = [data["selected_video"]]

    if not sel_files:
        return await call.answer("⚠️ هیچ فایلی انتخاب نشده است!", show_alert=True)

    await state.update_data(rename_targets=sel_files)
    await state.set_state(MainStates.waiting_batch_rename_pattern)

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔙 انصراف و بازگشت", callback_data="menu:file_mgr"))

    if len(sel_files) == 1:
        f_obj = Path(sel_files[0])
        prompt_text = (
            "✏️ **تغییر نام فایل**\n\n"
            f"📄 نام فعلی کامل (برای کپی لمس کنید):\n`{f_obj.name}`\n"
            f"🔹 نام بدون پسوند:\n`{f_obj.stem}`\n\n"
            "لطفاً **نام جدید فایل** را ارسال کنید (پسوند فایل به صورت خودکار حفظ می‌شود):"
        )
    else:
        file_list_str = "\n".join([f"`{i+1:02d}.` `{Path(p).name}`" for i, p in enumerate(sel_files[:15])])
        first_stem = Path(sel_files[0]).stem
        prompt_text = (
            f"✏️ **تغییر نام گروهی (`{len(sel_files)}` فایل انتخاب شده)**\n\n"
            f"📋 **ترتیب فایل‌ها برای شماره‌گذاری:**\n{file_list_str}\n\n"
            f"🔹 نمونه نام اولین فایل:\n`{first_stem}`\n\n"
            "💡 **راهنمای الگوی نام‌گذاری:**\n"
            "1️⃣ **با علامت `*`:** هر کجای نام که علامت `*` بگذارید، به ترتیب با `01`، `02`، `03` و... جایگزین می‌شود.\n"
            "2️⃣ **بدون علامت `*`:** شماره‌های `01`، `02` و... در انتهای نام اضافه می‌شوند.\n\n"
            "لطفاً نام یا الگوی جدید را ارسال کنید:"
        )

    await call.message.edit_text(prompt_text[:4000], reply_markup=kb.as_markup(), parse_mode="Markdown")


def _rename_files(targets: list[Path], pattern: str) -> list[Path]:
    finals = [src.with_name(_build_renamed_filename(pattern, src, i, len(targets)))
              for i, src in enumerate(targets, 1)]
    return rename_files_to(targets, finals)


@router.message(MainStates.waiting_batch_rename_pattern)
async def handle_batch_rename_submit(message: Message, state: FSMContext):
    pattern = (message.text or "").strip()
    if not pattern:
        return await message.answer("⚠️ لطفاً یک نام معتبر ارسال کنید:")

    data = await state.get_data()
    targets = [Path(p).resolve() for p in data.get("rename_targets", [])]
    if not targets:
        await state.set_state(None)
        return await message.answer("⚠️ فایل‌های انتخاب شده یافت نشدند.")

    try:
        renamed = _rename_files(targets, pattern)
    except (OSError, ValueError) as exc:
        return await message.answer(f"تغییر نام انجام نشد.\n{exc}")

    new_selected = [str(path) for path in renamed]
    renamed_preview = [f"• {path.name}" for path in renamed]
    await state.set_state(None)
    await state.update_data(fm_selected_files=new_selected)

    preview_block = "\n".join(renamed_preview[:15])
    await message.answer(
        f"نام {len(new_selected)} فایل تغییر کرد.\n\n{preview_block}"
    )
    curr_dir = Path(data.get("current_dir", targets[0].parent))
    await render_directory(message, state, curr_dir, page=data.get("fm_page", 0))


@router.callback_query(F.data.in_({"fact:batch_delete", "vact:delete_file"}))
async def cb_batch_delete_ask(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sel_files = sorted(data.get("fm_selected_files", []), key=_natural_sort_key)
    if call.data == "vact:delete_file":
        sel_files = [data["selected_video"]] if data.get("selected_video") else []

    if not sel_files:
        return await call.answer("⚠️ هیچ فایلی انتخاب نشده است!", show_alert=True)

    token = uuid.uuid4().hex[:12]
    await state.update_data(delete_targets=sel_files, delete_token=token)
    file_lines = "\n".join([f"• `{Path(p).name}`" for p in sel_files[:15]])

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text=f"✅ بله، حذف شود ({len(sel_files)} فایل)", callback_data=f"fact:confirm_batch_del:{token}"),
        InlineKeyboardButton(text="❌ انصراف", callback_data="menu:file_mgr"),
    )
    await call.message.edit_text(
        f"⚠️ **آیا از حذف دائمی `{len(sel_files)}` فایل زیر اطمینان دارید؟**\n\n{file_lines}",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("fact:confirm_batch_del"))
async def cb_batch_delete_confirm(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("delete_token") or call.data != f"fact:confirm_batch_del:{data['delete_token']}":
        return await call.answer("این درخواست حذف منقضی شده است.", show_alert=True)
    await state.update_data(delete_token=None)
    root = Path(cfg.get("paths", "workspace_dir")).resolve()
    targets = [Path(p) for p in data.get("delete_targets", []) if Path(p).resolve().is_relative_to(root)]
    deleted_count = 0

    for p in targets:
        try:
            if p.is_file():
                p.unlink(missing_ok=True)
                deleted_count += 1
        except Exception:
            pass

    await state.update_data(fm_selected_files=[], delete_targets=[])
    await call.answer(f"🗑 تعداد {deleted_count} فایل با موفقیت حذف شد!", show_alert=True)
    curr_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir")))
    await render_directory(call, state, curr_dir, page=data.get("fm_page", 0))


@router.callback_query(F.data == "fact:rename_dir")
async def cb_rename_dir_start(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()
    root_dir = Path(cfg.get("paths", "workspace_dir")).resolve()
    if curr_dir == root_dir:
        return await call.answer("⛔ پوشه اصلی Workspace قابل تغییر نام نیست!", show_alert=True)

    await state.set_state(MainStates.waiting_rename_dir)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔙 انصراف", callback_data="menu:file_mgr"))
    await call.message.edit_text(
        f"✏️ **تغییر نام پوشه**\n\n"
        f"📁 نام فعلی پوشه (برای کپی لمس کنید):\n`{curr_dir.name}`\n\n"
        "لطفاً **نام جدید پوشه** را ارسال کنید:",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.message(MainStates.waiting_rename_dir)
async def handle_rename_dir_submit(message: Message, state: FSMContext):
    new_name = re.sub(r'[<>:"/\\|?*]', "", (message.text or "").strip()).strip()
    if not new_name or safe_basename(new_name) != new_name:
        return await message.answer("⚠️ نام وارد شده معتبر نیست. دوباره بفرستید:")

    data = await state.get_data()
    curr_dir = Path(data["current_dir"]).resolve()
    new_dir = curr_dir.parent / new_name

    try:
        curr_dir.rename(new_dir)
    except Exception as e:
        return await message.answer(f"❌ خطا در تغییر نام پوشه:\n`{e}`", parse_mode="Markdown")

    await state.set_state(None)
    await state.update_data(current_dir=str(new_dir), fm_selected_files=[])
    await message.answer(f"✅ نام پوشه با موفقیت به `{new_dir.name}` تغییر یافت!", parse_mode="Markdown")
    await render_directory(message, state, new_dir, page=0)


@router.callback_query(F.data == "fact:delete_dir")
async def cb_delete_dir_ask(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()
    root_dir = Path(cfg.get("paths", "workspace_dir")).resolve()
    if root_dir not in curr_dir.parents:
        return await call.answer("⛔ پوشه اصلی Workspace قابل حذف نیست!", show_alert=True)

    token = uuid.uuid4().hex[:12]
    await state.update_data(delete_token=token, delete_dir=str(curr_dir))
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ بله، کل این پوشه حذف شود", callback_data=f"fact:confirm_del_dir:{token}"),
        InlineKeyboardButton(text="❌ انصراف", callback_data="menu:file_mgr"),
    )
    await call.message.edit_text(
        f"⚠️ **آیا از حذف کامل پوشه زیر و تمام محتویات داخل آن اطمینان دارید؟**\n\n"
        f"📁 `{curr_dir}`",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("fact:confirm_del_dir"))
async def cb_delete_dir_confirm(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("delete_token") or call.data != f"fact:confirm_del_dir:{data['delete_token']}":
        return await call.answer("این درخواست حذف منقضی شده است.", show_alert=True)
    curr_dir = Path(data["delete_dir"]).resolve()
    root = Path(cfg.get("paths", "workspace_dir")).resolve()
    if root not in curr_dir.parents or str(curr_dir) != data.get("current_dir"):
        return await call.answer("پوشهٔ انتخاب‌شده تغییر کرده است.", show_alert=True)
    await state.update_data(delete_token=None)
    parent_dir = curr_dir.parent
    dir_name = curr_dir.name

    try:
        shutil.rmtree(curr_dir)
    except Exception as e:
        return await call.answer(f"❌ خطا در حذف پوشه: {e}", show_alert=True)

    await state.update_data(current_dir=str(parent_dir), fm_selected_files=[])
    await call.answer(f"🗑 پوشه {dir_name} به طور کامل حذف شد!", show_alert=True)
    await render_directory(call, state, parent_dir, page=0)


# ==================== انتخاب مسیر مقصد در هاست دانلود برای CuteFTP 9 ====================
@router.callback_query(F.data.in_({"fact:upload_current_dir", "fact:upload_selected_files", "vact:upload_file"}))
async def cb_cuteftp_choose_destination(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()

    if call.data == "fact:upload_selected_files":
        sel_files = sorted(data.get("fm_selected_files", []), key=_natural_sort_key)
        if not sel_files:
            return await call.answer("⚠️ هیچ فایلی انتخاب نشده است!", show_alert=True)
        await state.update_data(cuteftp_upload_targets=sel_files)
        first_target = Path(sel_files[0]).resolve()
        target_desc = f"{len(sel_files)} فایل انتخاب‌شده"
        auto_remote_path = AutomationService.compute_server_remote_dir_for_local_path(first_target)
    elif call.data == "vact:upload_file":
        first_target = Path(data["selected_video"]).resolve()
        await state.update_data(cuteftp_upload_targets=[str(first_target)])
        target_desc = first_target.name
        auto_remote_path = AutomationService.compute_server_remote_dir_for_local_path(first_target)
    else:
        first_target = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()
        await state.update_data(cuteftp_upload_targets=[str(first_target)])
        target_desc = f"کل پوشه {first_target.name}"
        # برای آپلود کل پوشه، مسیر والد در سرور را به عنوان مقصد قرار می‌دهیم تا خود پوشه داخل آن ساخته شود
        auto_remote_path = AutomationService.compute_server_remote_dir_for_local_path(first_target)

    await state.update_data(cuteftp_auto_mapped_path=auto_remote_path)

    await call.message.edit_text(
        f"☁️ **آپلود مستقیم به سرور دانلود (بدون نیاز به GUI)**\n\n"
        f"📦 آیتم انتخاب شده برای آپلود:\n`{target_desc}`\n"
        f"🎯 مسیر هوشمند تشخیص داده شده در سرور:\n`{auto_remote_path}`\n\n"
        "در کدام مسیر از سرور دانلود آپلود شود؟",
        reply_markup=cuteftp_destination_kb(auto_remote_path),
        parse_mode="Markdown"
    )

async def _enqueue_cuteftp_targets(data: dict, remote_dest: str) -> str:
    targets = [Path(p) for p in data.get("cuteftp_upload_targets", [])]
    if not targets and data.get("cuteftp_upload_target"):
        targets = [Path(data["cuteftp_upload_target"])]

    title_label = targets[0].name if len(targets) == 1 else f"{len(targets)} فایل انتخابی"
    dest_title = "Current" if remote_dest == "__CURRENT__" else remote_dest
    task = await queue_engine.add_task(
        "upload",
        f"CuteFTP [{dest_title}]: {title_label}",
        CuteFTPService.upload_multiple_or_single,
        targets,
        remote_dest
    )
    return task.task_id


@router.callback_query(F.data.in_({"cftp_dest:current", "cftp_dest:auto_mapped"}))
async def cb_cuteftp_upload_to_current(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    remote_dest = data.get("cuteftp_auto_mapped_path") or "__CURRENT__"
    task_id = await _enqueue_cuteftp_targets(data, remote_dest)
    await state.clear()
    await call.message.edit_text(
        f"☁️ آپلود مستقیم به مسیر `{remote_dest}` در صف قرار گرفت!\n"
        f"🆔 کد تسک: `{task_id}`",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("cftp_dest:preset:"))
async def cb_cuteftp_upload_to_preset(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    destinations = CuteFTPService.get_saved_destinations()
    chosen_dest = destinations[idx]["path"]

    data = await state.get_data()
    task_id = await _enqueue_cuteftp_targets(data, chosen_dest)
    await state.clear()
    await call.message.edit_text(
        f"☁️ آپلود به مسیر `{chosen_dest}` در صف قرار گرفت!\n"
        f"🆔 کد تسک: `{task_id}`",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "cftp_dest:custom")
async def cb_cuteftp_ask_custom_path(call: CallbackQuery, state: FSMContext):
    await state.set_state(MainStates.waiting_custom_cuteftp_path)
    await call.message.edit_text(
        "✏️ **تایپ مسیر مقصد در هاست دانلود:**\n\n"
        "مسیر پوشه مورد نظر در هاست را وارد کنید (مثلاً `/English/Series/Severance/S02` یا `/English/Movies`):",
        parse_mode="Markdown"
    )


@router.message(MainStates.waiting_custom_cuteftp_path)
async def handle_custom_cuteftp_path(message: Message, state: FSMContext):
    remote_path = (message.text or "").strip()
    if not remote_path:
        return await message.answer("⚠️ لطفاً یک مسیر معتبر وارد کنید:")

    data = await state.get_data()
    task_id = await _enqueue_cuteftp_targets(data, remote_path)
    await state.clear()
    await message.answer(
        f"☁️ آپلود به مسیر `{remote_path}` آغاز شد!\n"
        f"🆔 کد تسک: `{task_id}`",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "cftp_dest:add_fav")
async def cb_cuteftp_add_fav_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(MainStates.waiting_new_fav_cuteftp_path)
    await call.message.edit_text(
        "➕ **افزودن مسیر جدید به دکمه‌های ثابت CuteFTP:**\n\n"
        "لطفاً نام و مسیر را با فرمت `نام | مسیر` ارسال کنید.\n"
        "مثال:\n`سریال‌های ۲۰۲۵ | /English/Series/2025`",
        parse_mode="Markdown"
    )


@router.message(MainStates.waiting_new_fav_cuteftp_path)
async def handle_new_fav_cuteftp_path(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if "|" in text:
        label, path = [x.strip() for x in text.split("|", 1)]
    else:
        label = text
        path = text

    CuteFTPService.add_saved_destination(label, path)
    await state.set_state(None)
    active_gui_path = await CuteFTPService.get_active_gui_remote_path()
    await message.answer(
        f"✅ مسیر `{path}` به لیست دکمه‌های ثابت CuteFTP اضافه شد!\nحالا مقصد آپلود را انتخاب کنید:",
        reply_markup=cuteftp_destination_kb(active_gui_path),
        parse_mode="Markdown"
    )

# ==================== هندلرهای دکمه‌های شیشه‌ای زیر نوتیفیکیشن‌ها ====================
@router.callback_query(F.data == "ntf:del_msg")
async def cb_notif_delete_message(call: CallbackQuery):
    """حذف پیام نوتیفیکیشن از صفحه چت تلگرام برای جلوگیری از شلوغی چت"""
    try:
        await call.message.delete()
    except Exception:
        await call.answer("⚠️ امکان حذف این پیام وجود ندارد.")


@router.callback_query(F.data.startswith("ntf:open:"))
async def cb_notif_open_folder_in_filemgr(call: CallbackQuery, state: FSMContext):
    """پرش مستقیم از روی نوتیفیکیشن به داخل همان پوشه در فایل‌منیجر"""
    from core.queue_manager import NOTIF_PATH_REGISTRY
    token = call.data.split(":")[2]
    path_str = NOTIF_PATH_REGISTRY.get(token)
    if not path_str or not Path(path_str).exists():
        return await call.answer("⚠️ این پوشه دیگر وجود ندارد یا جابجا شده است.", show_alert=True)

    await call.answer()
    target_p = Path(path_str)
    folder_p = target_p if target_p.is_dir() else target_p.parent
    await state.update_data(current_dir=str(folder_p), fm_selected_files=[])
    await render_directory(call, state, folder_p, page=0)


@router.callback_query(F.data.startswith("ntf:sauto:"))
async def cb_notif_run_smart_auto_on_folder(call: CallbackQuery, state: FSMContext):
    """شروع مستقیم اتوماسیون هوشمند روی پوشه دانلودشده از روی دکمه نوتیفیکیشن"""
    from core.queue_manager import NOTIF_PATH_REGISTRY
    from bot.subtitle_handlers import _render_smart_auto_browser
    token = call.data.split(":")[2]
    path_str = NOTIF_PATH_REGISTRY.get(token)
    if not path_str or not Path(path_str).exists():
        return await call.answer("⚠️ مسیر مورد نظر یافت نشد.", show_alert=True)

    target_p = Path(path_str)
    folder_p = target_p if target_p.is_dir() else target_p.parent
    await state.update_data(sauto_selected_eps=[])
    await _render_smart_auto_browser(call, state, folder_p, page=0)


@router.callback_query(F.data.startswith("qsv:"))
async def cb_queue_choose_upload_server(call: CallbackQuery):
    """ادامه‌دادن تسک آپلود پس از انتخاب یکی از سرورهای دارای پوشه مقصد."""
    parts = (call.data or "").split(":", 2)
    if len(parts) != 3:
        return await call.answer("درخواست انتخاب سرور معتبر نیست.", show_alert=True)

    _, task_id, server_id = parts
    resumed = await queue_engine.resume_task_with_server(task_id, server_id)
    if not resumed:
        return await call.answer(
            "این انتخاب منقضی شده یا تسک قبلاً توسط ادمین دیگری تعیین تکلیف شده است.",
            show_alert=True,
        )

    try:
        await call.message.edit_text(
            f"✅ سرور انتخاب شد: <code>{server_id}</code>\n"
            f"🆔 {'آپلودهای این دسته' if task_id.startswith('group-') else task_id} در صف قرار گرفت.",
            parse_mode="HTML",
            reply_markup=main_menu_kb(),
        )
    except Exception:
        pass
    await call.answer("انتخاب سرور ثبت شد.")


@router.callback_query(F.data.startswith("ntf:up:"))
async def cb_notif_quick_upload_file(call: CallbackQuery):
    """آپلود سریع فایل تولیدشده به مسیر متناظر سرور با ۱ کلیک از روی نوتیفیکیشن"""
    from core.queue_manager import NOTIF_PATH_REGISTRY
    token = call.data.split(":")[2]
    path_str = NOTIF_PATH_REGISTRY.get(token)
    if not path_str or not Path(path_str).exists():
        return await call.answer("⚠️ فایل مورد نظر یافت نشد.", show_alert=True)

    file_p = Path(path_str).resolve()
    remote_dir = AutomationService.compute_server_remote_dir_for_local_path(file_p)
    task = await queue_engine.add_task(
        "upload",
        f"QuickUpload [{remote_dir}]: {file_p.name}",
        CuteFTPService.upload_path,
        file_p,
        remote_dir
    )
    await call.answer(f"☁️ آپلود فایل در مسیر {remote_dir} به صف اضافه شد! (#{task.task_id})", show_alert=True)

# ==================== آپلود هوشمند تمام فایل‌های یک قسمت (SxxEyy) به پوشه‌های متناظر در سرور ====================
@router.callback_query(F.data == "fact:smart_ep_upload")
async def cb_smart_episode_upload_menu(call: CallbackQuery, state: FSMContext):
    """
    نمایش لیست قسمت‌های موجود در فصل فعلی (مثلاً داخل Severance/S02):
    با زدن روی هر قسمت، تمام فایل‌های آن قسمت در تمام زیرپوشه‌ها پیدا شده و هر کدام در جای متناسب خودش روی سرور آپلود می‌شود.
    """
    data = await state.get_data()
    curr_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()

    episodes = AutomationService.scan_all_episodes_anywhere_in_season(curr_dir)
    if not episodes:
        return await call.answer(
            "⚠️ هیچ فایلی با تگ قسمت (SxxEyy) در زیرپوشه‌های این مسیر یافت نشد!",
            show_alert=True
        )

    builder = InlineKeyboardBuilder()
    ep_btns = [
        InlineKeyboardButton(
            text=f"☁️ {ep}",
            callback_data=f"smartup_ep:{ep}"
        )
        for ep in episodes[:30]
    ]
    for i in range(0, len(ep_btns), 3):
        builder.row(*ep_btns[i:i + 3])

    builder.row(
        InlineKeyboardButton(
            text="☁️ آپلود هوشمند همه قسمت‌های این فصل",
            callback_data="smartup_ep:ALL"
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🔙 بازگشت به فایل‌منیجر",
            callback_data="menu:file_mgr"
        )
    )

    await call.message.edit_text(
        f"☁️ **آپلود هوشمند قسمت به سرور دانلود**\n"
        f"📂 مسیر فصل فعلی:\n`{curr_dir}`\n\n"
        "👇 **کدام قسمت را می‌خواهید آپلود کنید؟**\n"
        "*(ربات تمام زیرپوشه‌های کیفیت، سافت‌ساب، هاردساب، انکود و `srt` را می‌گردد و هر فایلِ آن قسمت را دقیقاً در پوشه متناظر خودش روی سرور آپلود می‌کند)*:",
        reply_markup=builder.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("smartup_ep:"))
async def cb_smart_episode_upload_execute(call: CallbackQuery, state: FSMContext):
    ep_choice = call.data.split(":")[1]
    data = await state.get_data()
    curr_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()

    if ep_choice == "ALL":
        episodes = AutomationService.scan_all_episodes_anywhere_in_season(curr_dir)
    else:
        episodes = [ep_choice]

    all_matched: list[tuple[Path, str]] = []
    for ep in episodes:
        all_matched.extend(
            AutomationService.collect_all_episode_files_for_smart_upload(curr_dir, ep)
        )

    if not all_matched:
        return await call.answer("⚠️ هیچ فایلی برای این قسمت یافت نشد!", show_alert=True)

    scheduled_lines = []
    for local_file, remote_dir in all_matched:
        task = await queue_engine.add_task(
            "upload",
            f"SmartUpload [{local_file.parent.name}]: {local_file.name}",
            CuteFTPService.upload_path,
            local_file,
            remote_dir
        )
        scheduled_lines.append(
            f"• `{local_file.parent.name}/{local_file.name}`\n  ⬅️ `{remote_dir}` (`#{task.task_id}`)"
        )

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="📊 مشاهده زنده وضعیت آپلودها", callback_data="menu:queues"))
    kb.row(InlineKeyboardButton(text="📂 بازگشت به فایل‌منیجر", callback_data="menu:file_mgr"))
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))

    preview = "\n".join(scheduled_lines[:15])
    if len(scheduled_lines) > 15:
        preview += f"\n_... و {len(scheduled_lines) - 15} فایل دیگر_"

    await call.message.edit_text(
        f"✅ **آپلود هوشمند `{ep_choice}` آغاز شد!**\n"
        f"تعداد **`{len(scheduled_lines)}` فایل** در پوشه‌های متناظر سرور صف‌بندی شدند:\n\n"
        f"{preview}",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )
