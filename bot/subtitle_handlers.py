import asyncio
import html
import logging
import math
import re
import shutil
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import call

from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, FSInputFile, InlineKeyboardButton
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config_loader import cfg
from core.file_names import safe_basename
from core.queue_manager import queue_engine, safe_throttled_edit_text
from services.downloader_service import DownloaderService
from services.subtitle_review import review_base_dir, reviewed_uploads, sample_report, save_aligned_subtitle
from services.subtitle_service import SubtitleService
from services.mkv_service import MKVService
from services.handbrake_service import HandBrakeService
from services.automation_service import AutomationService, AutomationPlan
from services.cuteftp_service import CuteFTPService
from bot.keyboards import (
    BROWSER_PAGE_SIZE, main_menu_kb, subtitle_folder_browser_kb,
    subtitle_source_kb, subtitle_file_found_kb, sync_options_kb,
    subtitle_mode_kb, skip_or_cancel_kb, presets_kb,
    output_destination_choice_kb, output_dest_tree_browser_kb,
    smart_auto_browser_kb, smart_auto_sub_name_kb,
    smart_auto_missing_en_kb, smart_auto_final_selection_kb,
    manual_encode_ass_qualities_kb
)

router = Router()
incoming_subtitle_router = Router()

# نگه‌داشتن reference تسک‌های مانیتور تا زمان پایان آن‌ها.
if "_ACTIVE_AUTOMATION_MONITORS" not in globals():
    _ACTIVE_AUTOMATION_MONITORS: set[asyncio.Task] = set()
if "PENDING_INCOMING_SUBTITLES" not in globals():
    PENDING_INCOMING_SUBTITLES: dict[str, dict] = {}
if "PENDING_REMOTE_SUBTITLE_DOWNLOADS" not in globals():
    PENDING_REMOTE_SUBTITLE_DOWNLOADS: dict[str, dict] = {}
if "_PENDING_SUBTITLE_ALBUMS" not in globals():
    _PENDING_SUBTITLE_ALBUMS: dict[tuple[int, int, str, str], dict[str, Any]] = {}


def _release_automation_monitor(task: asyncio.Task):
    _ACTIVE_AUTOMATION_MONITORS.discard(task)
    if task.cancelled():
        return
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error:
        logging.error(
            "Automation status monitor failed: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


async def _collect_subtitle_documents(
        messages: list[Message],
        destination_root: Path,
) -> tuple[list[Path], Path]:
    """Download one Telegram document/album into isolated staging folders and extract subtitle archives."""
    batch_root = cfg.data_dir / "_incoming_subs" / uuid.uuid4().hex[:10]
    batch_root.mkdir(parents=True, exist_ok=True)
    candidates: list[Path] = []

    try:
        for index, message in enumerate(sorted(messages, key=lambda item: item.message_id), start=1):
            document = message.document
            if not document:
                continue

            safe_name = safe_basename(document.file_name, f"subtitle_{index}.srt")

            file_path = batch_root / f"file_{index:02d}" / safe_name
            file_path.parent.mkdir(parents=True, exist_ok=True)
            suffix = file_path.suffix.lower()

            if suffix not in SubtitleService.SUB_EXTENSIONS and suffix not in SubtitleService.ARCHIVE_EXTENSIONS:
                continue

            await message.bot.download(document, destination=file_path)

            if suffix in SubtitleService.ARCHIVE_EXTENSIONS:
                extracted = SubtitleService.extract_archive(
                    file_path,
                    file_path.parent,
                    remove_archive=True,
                )
                candidates.extend(
                    Path(item).resolve()
                    for item in extracted
                    if Path(item).suffix.lower() in SubtitleService.SUB_EXTENSIONS
                )
            else:
                candidates.append(file_path.resolve())
    except Exception:
        shutil.rmtree(batch_root, ignore_errors=True)
        raise

    valid: list[Path] = []
    for subtitle_path in candidates:
        if not subtitle_path.exists() or subtitle_path.suffix.lower() not in SubtitleService.SUB_EXTENSIONS:
            continue
        try:
            SubtitleService.normalize_subtitle_file(subtitle_path)
        except Exception as exc:
            logging.warning("Could not normalize incoming subtitle %s: %s", subtitle_path.name, exc)
        valid.append(subtitle_path.resolve())

    fallback_season = AutomationService.extract_season_num_from_dir(destination_root)
    valid.sort(
        key=lambda item: _subtitle_episode_sort_key(item, fallback_season)
    )

    if not valid:
        shutil.rmtree(batch_root, ignore_errors=True)
        raise ValueError("هیچ فایل زیرنویس معتبری در فایل‌های ارسالی یا آرشیوها پیدا نشد.")

    return valid, batch_root


def _subtitle_episode_sort_key(subtitle_path: Path, fallback_season: int | None = None) -> tuple:
    episode_tag = AutomationService.extract_episode_tag(
        subtitle_path.name,
        fallback_season=fallback_season,
    )
    if episode_tag:
        match = re.search(r"S(\d{1,2})E(\d{1,3})", episode_tag, flags=re.IGNORECASE)
        if match:
            return (0, int(match.group(1)), int(match.group(2)), subtitle_path.name.casefold())
    episode_number = AutomationService.extract_episode_number_only(subtitle_path.name)
    if episode_number is not None:
        return (0, fallback_season or 0, episode_number, subtitle_path.name.casefold())
    return (1, 999, 999, subtitle_path.name.casefold())


def _persist_matched_subtitles(
        matched: dict[str, Path],
        destination_dir: Path,
        batch_root: Path,
) -> dict[str, Path]:
    """Move only matched items out of the temporary album folder; keep FSM paths stable for partial batches."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    persisted: dict[str, Path] = {}
    for episode_key, source_path in matched.items():
        source_path = Path(source_path)
        if not source_path.exists():
            continue
        target_path = destination_dir / source_path.name
        if target_path.exists() and target_path.resolve() != source_path.resolve():
            target_path = destination_dir / f"{source_path.stem}__{uuid.uuid4().hex[:6]}{source_path.suffix}"
        if source_path.resolve() != target_path.resolve():
            shutil.move(str(source_path), str(target_path))
        persisted[episode_key] = target_path.resolve()

    shutil.rmtree(batch_root, ignore_errors=True)
    return persisted


async def _queue_sauto_subtitle_album(
        message: Message,
        state: FSMContext,
        language: str,
) -> bool:
    """Collect Telegram document-album updates and process the whole album once it has arrived."""
    media_group_id = message.media_group_id
    if not media_group_id:
        return False

    user_id = message.from_user.id if message.from_user else 0
    key = (message.chat.id, user_id, str(media_group_id), language)
    current_state = await state.get_state()
    entry = _PENDING_SUBTITLE_ALBUMS.get(key)

    if entry is None:
        entry = {
            "messages": [],
            "state": current_state,
            "fsm": state,
            "task": None,
        }
        _PENDING_SUBTITLE_ALBUMS[key] = entry

    if all(item.message_id != message.message_id for item in entry["messages"]):
        entry["messages"].append(message)

    old_task = entry.get("task")
    if old_task and not old_task.done():
        old_task.cancel()

    async def flush_album():
        try:
            # Telegram delivers each document in an album as a separate update with the same media_group_id.
            await asyncio.sleep(1.8)
            active = _PENDING_SUBTITLE_ALBUMS.get(key)
            if active is not entry:
                return
            _PENDING_SUBTITLE_ALBUMS.pop(key, None)

            messages = sorted(entry["messages"], key=lambda item: item.message_id)
            fsm = entry["fsm"]
            if await fsm.get_state() != entry["state"]:
                await messages[0].answer(
                    "⚠️ مرحله اتوماسیون هنگام دریافت آلبوم تغییر کرده است؛ فایل‌ها پردازش نشدند. دوباره در مرحله زیرنویس ارسال کنید."
                )
                return

            if language == "FA":
                await _process_sauto_fa_sub_messages(messages, fsm)
            else:
                await _process_sauto_en_sub_messages(messages, fsm)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Failed to process %s subtitle album", language)
            try:
                await message.answer("❌ پردازش دسته‌ای زیرنویس‌ها با خطا مواجه شد. لطفاً دوباره ارسال کنید.")
            except Exception:
                pass

    entry["task"] = asyncio.create_task(flush_album())
    return True


class SubtitleStates(StatesGroup):
    reviewing_timing = State()
    sauto_browsing_dir = State()
    sauto_waiting_fa_sub = State()
    sauto_waiting_fa_sub_name = State()
    sauto_waiting_en_decision = State()
    sauto_waiting_en_upload = State()
    sauto_waiting_fullhd_source = State()
    sauto_waiting_hb_qualities = State()

    selecting_target_videos = State()
    waiting_manual_initial_mode = State()
    waiting_manual_encode_ass_qualities = State()
    waiting_fa_subtitle = State()
    waiting_en_subtitle = State()
    waiting_sync_choice = State()
    waiting_manual_sync_ms = State()
    waiting_custom_output_name = State()
    waiting_operation_mode = State()
    waiting_preset_choice = State()
    waiting_output_dest_choice = State()
    browsing_output_dest_dir = State()
    waiting_new_dest_subfolder_name = State()
    waiting_incoming_subtitle_search = State()
    waiting_incoming_subtitle_folder_reference = State()


def is_admin(user_id: int) -> bool:
    return user_id in cfg.get("telegram", "admin_ids", [])


def _natural_sort_key(path_str: str) -> list:
    name = Path(path_str).name.lower()
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


# ==============================================================================
# بخش اول: اتوماسیون کامل و هوشمند فیلم و چندقسمتی سریال (همراه با صفحه‌بندی پوشه‌ها)
# ==============================================================================

async def _render_smart_auto_browser(
        call_or_msg: CallbackQuery | Message,
        state: FSMContext,
        current_dir: Path,
        page: int = 0
):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    AutomationService.ensure_workspace_root_categories()
    current_dir = current_dir.resolve()
    current_dir.mkdir(parents=True, exist_ok=True)

    folders = sorted(
        [
            p for p in current_dir.iterdir()
            if p.is_dir()
               and not p.name.startswith("_")
               and p.name != "browser_profile"
               and not p.name.lower().endswith("-softsub")
               and not p.name.lower().endswith("-hardsub")
               and p.name.lower() not in ("softsub", "hardsub", "srt", "sub")
        ],
        key=lambda x: x.name.lower()
    )
    detected_eps = AutomationService.scan_available_episodes_in_season(current_dir)
    is_root = (current_dir == workspace)

    total_folders = len(folders)
    total_pages = max(1, math.ceil(total_folders / BROWSER_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * BROWSER_PAGE_SIZE
    end_idx = start_idx + BROWSER_PAGE_SIZE

    data = await state.get_data()
    prev_dir = data.get("sauto_curr_dir")
    selected_eps = set(data.get("sauto_selected_eps", [])) if prev_dir == str(current_dir) else set()
    selected_eps = {ep for ep in selected_eps if ep in detected_eps}

    await state.set_state(SubtitleStates.sauto_browsing_dir)
    await state.update_data(
        sauto_curr_dir=str(current_dir),
        sauto_subfolders=[str(f.resolve()) for f in folders],
        sauto_detected_eps=detected_eps,
        sauto_selected_eps=sorted(list(selected_eps)),
        sauto_page=page
    )

    folder_lines = [
        f"`[{i + 1}]` 📁 `{folders[i].name}`"
        for i in range(start_idx, min(end_idx, total_folders))
    ]
    list_block = "\n".join(folder_lines) if folder_lines else "_(زیرپوشه‌ای وجود ندارد)_"

    ep_badge = ""
    if detected_eps:
        ep_badge = (
            f"\n🎞 **قسمت‌های موجود در این فصل ({len(detected_eps)} قسمت):**\n"
            f"`{', '.join(detected_eps)}`\n"
            f"✅ **قسمت‌های انتخاب‌شده:** `{len(selected_eps)}` قسمت\n"
        )

    page_badge = f" (صفحه {page + 1} از {total_pages} - کل: {total_folders})" if total_pages > 1 else ""

    text = (
        f"🚀 **اتوماسیون کامل و هوشمند{page_badge}**\n"
        f"📂 مسیر فعلی:\n`{current_dir}`\n"
        f"{ep_badge}\n"
        f"📋 **پوشه‌های این صفحه:**\n{list_block}\n\n"
        "💡 **راهنما:**\n"
        "• برای **سریال / انیمه**: وارد پوشه فصل (مثلاً `Series/Name/S01`) شوید، قسمت‌های مورد نظر را تیک (`✅`) بزنید و دکمه **«🚀 شروع اتوماسیون»** را فشار دهید.\n"
        "• برای **فیلم**: وارد پوشه فیلم در `Movies/` شوید و دکمه اجرای اتوماسیون را بزنید."
    )
    kb = smart_auto_browser_kb(folders, current_dir, is_root, detected_eps, selected_eps, page=page)

    if isinstance(call_or_msg, CallbackQuery):
        try:
            await call_or_msg.message.edit_text(text[:4000], reply_markup=kb, parse_mode="Markdown")
        except Exception:
            await call_or_msg.answer()
    else:
        await call_or_msg.answer(text[:4000], reply_markup=kb, parse_mode="Markdown")


@router.callback_query(F.data == "menu:smart_auto")
async def cb_smart_auto_start(call: CallbackQuery, state: FSMContext):
    await state.clear()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await _render_smart_auto_browser(call, state, workspace, page=0)


@router.callback_query(F.data == "fact:run_smart_auto_here")
async def cb_run_smart_auto_from_filemgr(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = Path(data.get("current_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await state.update_data(sauto_selected_eps=[])
    await _render_smart_auto_browser(call, state, curr_dir, page=0)


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data.startswith("sauto:page:"))
async def cb_sauto_change_page(call: CallbackQuery, state: FSMContext):
    page = int(call.data.split(":")[2])
    data = await state.get_data()
    curr_dir = Path(data.get("sauto_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await _render_smart_auto_browser(call, state, curr_dir, page=page)


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data.startswith("sauto:open:"))
async def cb_sauto_open_dir(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    subfolders = data.get("sauto_subfolders", [])
    if idx < len(subfolders):
        await _render_smart_auto_browser(call, state, Path(subfolders[idx]), page=0)


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data == "sauto:up")
async def cb_sauto_up(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr = Path(data.get("sauto_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent = curr.parent if curr != workspace else workspace
    await _render_smart_auto_browser(call, state, parent, page=0)


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data.startswith("sauto:ep_toggle:"))
async def cb_sauto_toggle_episode(call: CallbackQuery, state: FSMContext):
    ep_tag = call.data.split(":")[2]
    data = await state.get_data()
    selected = set(data.get("sauto_selected_eps", []))
    if ep_tag in selected:
        selected.remove(ep_tag)
    else:
        selected.add(ep_tag)
    await state.update_data(sauto_selected_eps=sorted(list(selected)))
    curr_dir = Path(data["sauto_curr_dir"]).resolve()
    await _render_smart_auto_browser(call, state, curr_dir, page=data.get("sauto_page", 0))


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data == "sauto:ep_all")
async def cb_sauto_toggle_all_episodes(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    detected = data.get("sauto_detected_eps", [])
    selected = set(data.get("sauto_selected_eps", []))
    if detected and all(ep in selected for ep in detected):
        selected.clear()
    else:
        selected = set(detected)
    await state.update_data(sauto_selected_eps=sorted(list(selected)))
    curr_dir = Path(data["sauto_curr_dir"]).resolve()
    await _render_smart_auto_browser(call, state, curr_dir, page=data.get("sauto_page", 0))


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data == "sauto:ep_proceed")
async def cb_sauto_proceed_selected_episodes(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_eps = sorted(data.get("sauto_selected_eps", []))
    if not selected_eps:
        return await call.answer("⚠️ حداقل یک قسمت را تیک بزنید!", show_alert=True)
    curr_dir = Path(data["sauto_curr_dir"]).resolve()
    incoming = data.get("sauto_incoming_subs", [])
    if incoming:
        return await _show_incoming_subtitle_actions(
            call, curr_dir, [Path(p) for p in incoming], selected_eps,
            server_id=data.get("sauto_server_id"),
        )
    await _init_smart_auto_batch(call, state, curr_dir, selected_eps)


@router.callback_query(SubtitleStates.sauto_browsing_dir, F.data == "sauto:select_dir")
async def cb_sauto_select_dir(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = Path(data["sauto_curr_dir"]).resolve()
    eps = AutomationService.scan_available_episodes_in_season(curr_dir)
    incoming = data.get("sauto_incoming_subs", [])
    if incoming:
        return await _show_incoming_subtitle_actions(
            call, curr_dir, [Path(p) for p in incoming], eps,
            server_id=data.get("sauto_server_id"),
        )
    await _init_smart_auto_batch(call, state, curr_dir, eps)


async def _init_smart_auto_batch(
        call_or_msg: CallbackQuery | Message,
        state: FSMContext,
        target_dir: Path,
        selected_episodes: list[str],
        pre_uploaded_subs: list[Path] | None = None
):
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, selected_episodes)
    if not plans:
        msg = f"⚠️ هیچ فایل ویدئویی خامی در پوشه `{target_dir.name}` یافت نشد!"
        if isinstance(call_or_msg, CallbackQuery):
            return await call_or_msg.answer(msg, show_alert=True)
        return await call_or_msg.answer(msg, parse_mode="Markdown")

    first_plan = plans[0]
    ep_tags = [p.season_ep_tag for p in plans if p.season_ep_tag]
    selected_ep_nums = {int(ep.split("E")[1]) for ep in ep_tags if "E" in ep}

    # فایل‌های ارسالی کاربر را پیش از تحلیل/اتوماسیون در پوشه استاندارد FA یا EN قرار بده.
    # در غیر این صورت Queue ممکن است فایل موقت _incoming_subs را به‌عنوان مسیر مقصد FTP تشخیص دهد.
    placed_fa_subs: list[Path] = []
    for source_sub in pre_uploaded_subs or []:
        source_sub = Path(source_sub)
        if not source_sub.exists() or source_sub.suffix.lower() not in SubtitleService.SUB_EXTENSIONS:
            continue

        low_sub_name = source_sub.name.casefold()
        is_english_upload = (
                low_sub_name.startswith("en_")
                or ".en." in low_sub_name
                or low_sub_name.endswith(("_en.srt", "_en.ass", "_en.ssa"))
        )
        if is_english_upload and first_plan.category != "Anime":
            destination_dir = first_plan.en_sub_dest_dir
        else:
            destination_dir = first_plan.fa_sub_dest_dir

        destination_dir.mkdir(parents=True, exist_ok=True)
        destination_sub = destination_dir / source_sub.name
        if source_sub.resolve() != destination_sub.resolve():
            shutil.copy2(source_sub, destination_sub)
        if destination_sub.suffix.lower() == ".srt":
            SubtitleService.normalize_srt_utf8(destination_sub)

        if is_english_upload and first_plan.category != "Anime":
            fallback_season = AutomationService.extract_season_num_from_dir(first_plan.base_dir)
            sub_ep = AutomationService.extract_episode_tag(
                destination_sub.name,
                fallback_season=fallback_season,
            )
            for plan_item in plans:
                if not sub_ep or not plan_item.season_ep_tag or plan_item.season_ep_tag == sub_ep:
                    plan_item.existing_en_sub = destination_sub.resolve()
        else:
            placed_fa_subs.append(destination_sub.resolve())

    if pre_uploaded_subs is not None:
        pre_uploaded_subs = placed_fa_subs

    await state.update_data(
        sauto_target_dir=str(target_dir),
        sauto_ep_tags=ep_tags,
        sauto_is_series=first_plan.is_series,
        sauto_fa_dest_dir=str(first_plan.fa_sub_dest_dir),
        sauto_en_dest_dir=str(first_plan.en_sub_dest_dir),
        sauto_fa_sub_map={},
        sauto_en_sub_map={},
    )

    raw_local_subs = AutomationService.collect_all_local_fa_subtitles_in_dir(
        first_plan.base_dir, first_plan.fa_sub_dest_dir
    )

    valid_local_subs: list[Path] = []
    for sub_p in raw_local_subs:
        if not first_plan.is_series or not ep_tags:
            valid_local_subs.append(sub_p)
            continue

        sub_s_e = AutomationService.extract_episode_tag(sub_p.name)
        sub_e_num = AutomationService.extract_episode_number_only(sub_p.name)

        if sub_s_e:
            if sub_s_e in ep_tags:
                valid_local_subs.append(sub_p)
        elif sub_e_num is not None:
            if sub_e_num in selected_ep_nums:
                valid_local_subs.append(sub_p)
        else:
            valid_local_subs.append(sub_p)

    uploaded = AutomationService.prefer_styled_fa_subtitles(pre_uploaded_subs or [])
    local = AutomationService.prefer_styled_fa_subtitles(valid_local_subs)
    all_candidate_subs = uploaded + [p for p in local if p not in (pre_uploaded_subs or [])]

    matched_map = AutomationService.match_subtitles_to_episodes(plans, all_candidate_subs)
    if len(plans) == 1 and len(all_candidate_subs) == 1 and not matched_map:
        only_key = plans[0].season_ep_tag if (plans[0].is_series and plans[0].season_ep_tag) else "MOVIE"
        matched_map[only_key] = all_candidate_subs[0]

    required_keys = ep_tags if ep_tags else ["MOVIE"]
    if all(k in matched_map for k in required_keys):
        return await _place_and_ask_fa_sub_names(call_or_msg, state, plans, matched_map)

    await state.set_state(SubtitleStates.sauto_waiting_fa_sub)
    await state.update_data(
        sauto_partial_fa_map={k: str(v) for k, v in matched_map.items()},
        sauto_existing_fa_candidates=[str(p) for p in all_candidate_subs]
    )

    kb = InlineKeyboardBuilder()
    if matched_map:
        kb.row(
            InlineKeyboardButton(
                text=f"▶️ ادامه با همین {len(matched_map)} زیرنویس یافت‌شده",
                callback_data="sauto_fa:use_partial"
            )
        )
    if len(plans) == 1 and all_candidate_subs:
        for idx, f_sub in enumerate(all_candidate_subs[:10]):
            kb.row(
                InlineKeyboardButton(
                    text=f"📄 [{idx + 1}] انتخاب دستی: {f_sub.name[:34]}",
                    callback_data=f"sauto_pickfa:{idx}"
                )
            )
    kb.row(InlineKeyboardButton(text="🔙 انصراف", callback_data="menu:home"))

    total_soft = sum(len(p.softsub_targets) for p in plans)
    total_fhd = sum(1 for p in plans if p.fullhd_source_video)

    status_lines = []
    for p in plans:
        key = p.season_ep_tag or "MOVIE"
        if key in matched_map:
            status_lines.append(f"✅ `{key}`: `{matched_map[key].name}`")
        else:
            status_lines.append(f"❌ `{key}`: _زیرنویس فارسی این قسمت در پوشه یافت نشد_")

    ep_status_block = "\n".join(status_lines)

    info_text = (
        f"🚀 **اتوماسیون هوشمند آماده شد!**\n\n"
        f"🎬 عنوان: **`{first_plan.series_title}`**\n"
        f"🎞 قسمت‌های انتخاب‌شده: **`{', '.join(ep_tags) if ep_tags else 'فیلم سینمایی'}`**\n"
        f"📦 مجموع فایل‌های خام برای سافت‌ساب: **`{total_soft}` فایل**\n"
        f"🔥 سورس‌های آماده هاردساب (`FullHD`): **`{total_fhd}` فایل**\n\n"
        f"📋 **وضعیت زیرنویس فارسی در پوشه:**\n{ep_status_block}\n\n"
        "📤 **می‌توانید زیرنویس‌های فارسی همه قسمت‌ها را یک‌جا به‌صورت آلبوم فایل ارسال کنید.** نام هر فایل باید شماره قسمت مثل E01 یا S02E01 را داشته باشد تا خودکار مرتب و به همان قسمت وصل شود. فرمت‌ها: `.srt` / `.ass` / `.ssa` / `.zip` / `.rar`."
    )

    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(info_text[:4000], reply_markup=kb.as_markup(), parse_mode="Markdown")
    else:
        await call_or_msg.answer(info_text[:4000], reply_markup=kb.as_markup(), parse_mode="Markdown")


@router.callback_query(SubtitleStates.sauto_waiting_fa_sub, F.data == "sauto_fa:use_partial")
async def cb_sauto_use_partial_fa(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    partial_map = {k: Path(v) for k, v in data.get("sauto_partial_fa_map", {}).items()}
    if not partial_map:
        return await call.answer("⚠️ هیچ زیرنویسی تطبیق نیافته است!", show_alert=True)

    target_dir = Path(data["sauto_target_dir"])
    ep_tags = [k for k in data.get("sauto_ep_tags", []) if k in partial_map]
    await state.update_data(sauto_ep_tags=ep_tags)
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    await _place_and_ask_fa_sub_names(call, state, plans, partial_map)


@router.callback_query(SubtitleStates.sauto_waiting_fa_sub, F.data.startswith("sauto_pickfa:"))
async def cb_sauto_pick_existing_fa(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[1])
    data = await state.get_data()
    cands = data.get("sauto_existing_fa_candidates", [])
    if idx >= len(cands):
        return await call.answer("⚠️ فایل یافت نشد.")
    chosen_fa = Path(cands[idx])
    target_dir = Path(data["sauto_target_dir"])
    ep_tags = data.get("sauto_ep_tags", [])
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    key = plans[0].season_ep_tag if (plans[0].is_series and plans[0].season_ep_tag) else "MOVIE"
    await _place_and_ask_fa_sub_names(call, state, plans, {key: chosen_fa})


async def _process_sauto_fa_sub_messages(messages: list[Message], state: FSMContext):
    message = messages[0]
    data = await state.get_data()
    target_dir = Path(data["sauto_target_dir"])
    ep_tags = data.get("sauto_ep_tags", [])
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    if not plans:
        return await message.answer("❌ برای این مسیر، پلن اتوماسیون معتبری پیدا نشد.")

    fa_dir = plans[0].fa_sub_dest_dir
    try:
        new_subs, batch_root = await _collect_subtitle_documents(messages, fa_dir)
    except Exception as exc:
        return await message.answer(f"❌ دریافت زیرنویس‌ها ناموفق بود: {html.escape(str(exc))}")

    fallback_season = AutomationService.extract_season_num_from_dir(plans[0].base_dir)
    new_subs.sort(key=lambda item: _subtitle_episode_sort_key(item, fallback_season))
    new_subs = AutomationService.prefer_styled_fa_subtitles(new_subs)
    matched_map = AutomationService.match_subtitles_to_episodes(plans, new_subs)

    if len(plans) == 1 and len(new_subs) == 1 and not matched_map:
        only_key = plans[0].season_ep_tag if (plans[0].is_series and plans[0].season_ep_tag) else "MOVIE"
        matched_map[only_key] = new_subs[0]

    matched_source_paths = {Path(value).resolve() for value in matched_map.values()}
    persisted_map = _persist_matched_subtitles(matched_map, fa_dir, batch_root)
    partial_prev = {
        key: Path(value)
        for key, value in data.get("sauto_partial_fa_map", {}).items()
        if Path(value).exists()
    }
    partial_prev.update(persisted_map)

    required_keys = ep_tags if ep_tags else ["MOVIE"]
    if all(key in partial_prev for key in required_keys):
        ordered_map = {key: partial_prev[key] for key in required_keys}
        return await _place_and_ask_fa_sub_names(message, state, plans, ordered_map)

    await state.update_data(
        sauto_partial_fa_map={key: str(value) for key, value in partial_prev.items()}
    )
    missing_keys = [key for key in required_keys if key not in partial_prev]
    matched_lines = [
        f"✅ {key}: {Path(partial_prev[key]).name}"
        for key in required_keys
        if key in partial_prev
    ]
    unmatched_names = [
        Path(item).name
        for item in new_subs
        if Path(item).resolve() not in matched_source_paths
    ]

    kb = InlineKeyboardBuilder()
    if partial_prev:
        kb.row(
            InlineKeyboardButton(
                text=f"▶️ ادامه با همین {len(partial_prev)} قسمت تطبیق‌یافته",
                callback_data="sauto_fa:use_partial"
            )
        )
    kb.row(InlineKeyboardButton(text="🔙 انصراف", callback_data="menu:home"))

    status = "\n".join(matched_lines) if matched_lines else "هنوز زیرنویسی با شماره قسمت قابل‌تطبیق پیدا نشد."
    unmatched_note = ""
    if unmatched_names:
        unmatched_note = "\n\nفایل‌های بدون تطبیق:\n" + "\n".join(f"• {name}" for name in unmatched_names[:8])

    await message.answer(
        f"📥 تعداد {len(new_subs)} فایل زیرنویس دریافت شد و بر اساس شماره قسمت (Eyy) مرتب شد.\n"
        f"✅ تطبیق‌یافته: {len(partial_prev)} از {len(required_keys)} قسمت\n\n"
        f"{status}\n\n"
        f"⏳ قسمت‌های باقی‌مانده: {', '.join(missing_keys) if missing_keys else '—'}"
        f"{unmatched_note}\n\n"
        "می‌توانید زیرنویس‌های باقی‌مانده را در یک آلبوم دیگر بفرستید یا ادامه را انتخاب کنید:",
        reply_markup=kb.as_markup(),
    )


@router.message(SubtitleStates.sauto_waiting_fa_sub, F.document)
async def handle_sauto_fa_sub_upload(message: Message, state: FSMContext):
    if await _queue_sauto_subtitle_album(message, state, "FA"):
        return
    await _process_sauto_fa_sub_messages([message], state)


async def _place_and_ask_fa_sub_names(
        call_or_msg: CallbackQuery | Message,
        state: FSMContext,
        plans: list[AutomationPlan],
        fa_sub_map: dict[str, Path]
):
    first_plan = plans[0]
    fa_dir = first_plan.fa_sub_dest_dir
    fa_dir.mkdir(parents=True, exist_ok=True)

    placed_map: dict[str, str] = {}
    suggested_map: dict[str, str] = {}

    for p in plans:
        key = p.season_ep_tag if (p.is_series and p.season_ep_tag) else "MOVIE"
        sub_p = fa_sub_map.get(key)
        if not sub_p or not sub_p.exists():
            continue

        if sub_p.suffix.lower() == ".srt":
            SubtitleService.normalize_srt_utf8(sub_p)

        if sub_p.parent.resolve() != fa_dir.resolve():
            dest_p = fa_dir / sub_p.name
            if dest_p.exists():
                dest_p.unlink(missing_ok=True)
            shutil.move(str(sub_p), str(dest_p))
            sub_p = dest_p

        sug_name = AutomationService.build_standard_subtitle_filename(
            series_or_movie_title=p.series_title,
            season_ep_tag=p.season_ep_tag,
            source_type=p.source_type,
            lang="FA",
            ext=sub_p.suffix,
            year=AutomationService.extract_media_year(
                p.series_title,
                p.base_dir.name,
                p.base_dir.parent.name,
                *(target.raw_video.name for target in p.softsub_targets),
            ),
        )

        placed_map[key] = str(sub_p.resolve())
        suggested_map[key] = sug_name

    await state.update_data(
        sauto_fa_sub_map=placed_map,
        sauto_suggested_fa_map=suggested_map
    )
    await state.set_state(SubtitleStates.sauto_waiting_fa_sub_name)

    if len(placed_map) == 1:
        only_key = next(iter(placed_map))
        curr_p = Path(placed_map[only_key])
        sug_n = suggested_map[only_key]
        text = (
            f"✅ زیرنویس فارسی در مسیر استاندارد قرار گرفت:\n"
            f"📂 `{fa_dir}`\n\n"
            f"📄 **نام فعلی زیرنویس:**\n`{curr_p.name}`\n"
            f"✨ **نام استاندارد پیشنهادی:**\n`{sug_n}`\n\n"
            "✏️ **نام فایل زیرنویس فارسی چه باشد؟** (روی دکمه‌ها کلیک کنید یا نام دلخواه را بفرستید):"
        )
        kb = smart_auto_sub_name_kb(sug_n, curr_p.name)
    else:
        preview_lines = [
            f"• `{k}`: `{Path(placed_map[k]).name}` ⬅️ `{suggested_map[k]}`"
            for k in sorted(placed_map.keys())[:12]
        ]
        first_sug = next(iter(suggested_map.values()))
        text = (
                f"✅ تعداد **`{len(placed_map)}` فایل زیرنویس فارسی** در پوشه `{fa_dir}` قرار گرفتند!\n\n"
                f"📋 **پیش‌نمایش نام‌های استاندارد پیشنهادی (`{{name}}.S{{xx}}E{{yy}}.{first_plan.source_type}.FA.srt`):**\n"
                + "\n".join(preview_lines)
                + "\n\n✏️ **نام زیرنویس‌ها چگونه تنظیم شود؟**"
        )
        kb = smart_auto_sub_name_kb(f"استاندارد برای همه ({first_sug})", "حفظ نام فعلی همه فایل‌ها")

    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(text[:4000], reply_markup=kb, parse_mode="Markdown")
    else:
        await call_or_msg.answer(text[:4000], reply_markup=kb, parse_mode="Markdown")


def _ensure_anime_dual_ass_and_srt_in_folder(plans: list[AutomationPlan], final_fa_map: dict[str, str]):
    """
    مخصوص انیمه:
    اگر زیرنویس فارسی با فرمت .ass یا .ssa باشد، علاوه بر نگه داشتن خود فایل .ass (برای سافت‌ساب/هاردساب)،
    یک نسخه کاملاً کانورت‌شده و تمیز با فرمت .srt هم در همان پوشه srt (بدون زیرپوشه) می‌سازد!
    """
    if not plans or plans[0].category != "Anime":
        return

    for key, path_str in list(final_fa_map.items()):
        sub_p = Path(path_str)
        if sub_p.exists() and sub_p.suffix.lower() in (".ass", ".ssa"):
            srt_sibling = sub_p.with_suffix(".srt")
            try:
                SubtitleService.convert_ass_to_srt_file(sub_p, srt_sibling)
            except Exception as e:
                logging.warning(f"Failed to convert Anime ASS to SRT for {sub_p.name}: {e}")


@router.callback_query(SubtitleStates.sauto_waiting_fa_sub_name, F.data.startswith("sauto_subname:"))
async def cb_sauto_fa_sub_name_choice(call: CallbackQuery, state: FSMContext):
    choice = call.data.split(":")[1]
    data = await state.get_data()
    placed_map: dict[str, str] = data.get("sauto_fa_sub_map", {})
    suggested_map: dict[str, str] = data.get("sauto_suggested_fa_map", {})
    final_fa_map: dict[str, str] = {}

    for key, path_str in placed_map.items():
        curr_fa = Path(path_str)
        if choice == "standard" and key in suggested_map:
            new_path = curr_fa.with_name(suggested_map[key])
            if curr_fa.resolve() != new_path.resolve():
                if new_path.exists():
                    new_path.unlink(missing_ok=True)
                curr_fa.rename(new_path)
                curr_fa = new_path
        SubtitleService.normalize_subtitle_file(curr_fa)
        final_fa_map[key] = str(curr_fa.resolve())

    await state.update_data(sauto_final_fa_map=final_fa_map)
    await _check_english_sub_batch_step(call, state)


@router.message(SubtitleStates.sauto_waiting_fa_sub_name)
async def handle_sauto_custom_fa_sub_name(message: Message, state: FSMContext):
    raw_pattern = re.sub(r'[<>:"/\\|?]', "", (message.text or "").strip()).strip()
    if not raw_pattern:
        return await message.answer("⚠️ نام وارد شده معتبر نیست. دوباره بفرستید:")

    data = await state.get_data()
    placed_map: dict[str, str] = data.get("sauto_fa_sub_map", {})
    suggested_map: dict[str, str] = data.get("sauto_suggested_fa_map", {})
    final_fa_map: dict[str, str] = {}
    sorted_keys = sorted(placed_map.keys())
    total = len(sorted_keys)

    for idx, key in enumerate(sorted_keys, start=1):
        curr_fa = Path(placed_map[key])
        ext = curr_fa.suffix

        if raw_pattern == "1":
            target_name = suggested_map.get(key, curr_fa.name)
        elif raw_pattern == "2":
            target_name = curr_fa.name
        else:
            pat = raw_pattern
            if pat.lower().endswith(ext.lower()):
                pat = pat[:-len(ext)]
            ep_num_str = key.split("E")[1] if ("E" in key and key != "MOVIE") else f"{idx:02d}"
            if "*" in pat:
                stem = pat.replace("*", ep_num_str)
            elif total > 1:
                stem = f"{pat}{ep_num_str}"
            else:
                stem = pat
            if not stem.lower().endswith(".fa"):
                stem += ".FA"
            target_name = f"{stem}{ext}"

        new_path = curr_fa.with_name(target_name)
        if curr_fa.resolve() != new_path.resolve():
            if new_path.exists():
                new_path.unlink(missing_ok=True)
            curr_fa.rename(new_path)
            curr_fa = new_path
        SubtitleService.normalize_subtitle_file(curr_fa)
        final_fa_map[key] = str(curr_fa.resolve())

    await state.update_data(sauto_final_fa_map=final_fa_map)
    await _check_english_sub_batch_step(message, state)


async def _check_english_sub_batch_step(call_or_msg: CallbackQuery | Message, state: FSMContext):
    data = await state.get_data()
    target_dir = Path(data["sauto_target_dir"])
    ep_tags = data.get("sauto_ep_tags", [])
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)

    if plans and plans[0].category == "Anime":
        _ensure_anime_dual_ass_and_srt_in_folder(
            plans,
            data.get("sauto_final_fa_map", {}),
        )
        await state.update_data(sauto_final_en_map={}, sauto_non_en_candidates=[])
        return await _prompt_final_automation_choices_step(
            call_or_msg,
            state,
            plans,
            en_note=(
                "🎌 **حالت انیمه:** زیرنویس در پوشه srt آماده است؛ "
                "استخراج زیرنویس انگلیسی در این مرحله انجام نمی‌شود."
            ),
        )

    en_map: dict[str, str] = dict(data.get("sauto_final_en_map", {}) or {})
    missing: list[str] = []
    extracted: list[str] = []
    non_en_candidates: list[dict] = []

    for plan in plans:
        key = plan.season_ep_tag if (plan.is_series and plan.season_ep_tag) else "MOVIE"
        if key in en_map and Path(en_map[key]).is_file():
            continue

        existing = plan.existing_en_sub
        if existing and existing.is_file() and existing.stat().st_size > 0:
            en_map[key] = str(existing.resolve())
            continue

        try:
            extracted_path = await AutomationService.extract_english_subtitle_for_plan(plan)
        except Exception:
            logging.exception("Smart automation could not extract English subtitle for %s", key)
            extracted_path = None

        if extracted_path and extracted_path.is_file() and extracted_path.stat().st_size > 0:
            en_map[key] = str(extracted_path.resolve())
            extracted.append(key)
        else:
            missing.append(key)
            try:
                cands = await AutomationService.find_non_english_or_und_subtitle_tracks_for_plan(plan)
                non_en_candidates.extend(cands)
            except Exception:
                logging.exception("Could not inspect non-EN/und subtitle tracks for %s", key)

    await state.update_data(
        sauto_final_en_map=en_map,
        sauto_non_en_candidates=non_en_candidates,
    )

    en_note_parts = []
    if en_map:
        en_note_parts.append(
            f"✅ زیرنویس انگلیسی آماده است: `{', '.join(sorted(en_map))}`"
        )
    if extracted:
        en_note_parts.append(
            "📤 زیرنویس EN در اتوماسیون از FullHD یا یکی از کیفیت‌های دیگر استخراج شد: "
            f"`{', '.join(extracted)}`"
        )

    if not missing:
        return await _prompt_final_automation_choices_step(
            call_or_msg,
            state,
            plans,
            en_note="\n".join(en_note_parts) or "✅ زیرنویس انگلیسی آماده است.",
        )

    en_note_parts.append(
        "⚠️ پس از بررسی FullHD و تمام فایل‌های کیفیت موجود، ترک انگلیسیِ صریح "
        f"برای این موارد پیدا نشد: `{', '.join(missing)}`."
    )

    if non_en_candidates:
        cand_lines = []
        for idx, cand in enumerate(non_en_candidates[:8], start=1):
            t_name = f" | نام: `{cand['track_name']}`" if cand.get("track_name") else ""
            cand_lines.append(
                f"{idx}. `{cand['plan_key']}` — فایل `{cand['video_name']}`\n"
                f"   🔹 Track `#{cand['track_id']}` | زبان: `{cand['language']}`{t_name}"
            )
        en_note_parts.append(
            "🔎 **زیرنویس غیرانگلیسی یا با زبان نامشخص (`und`) روی فایل‌های خام پیدا شد:**\n"
            + "\n".join(cand_lines)
            + "\n\n❓ آیا می‌خواهید یکی از این زیرنویس‌ها به عنوان **زیرنویس انگلیسی (EN)** اضافه شود؟"
        )
    else:
        en_note_parts.append(
            "می‌توانید زیرنویس انگلیسی آماده را دستی ارسال کنید یا بدون آن ادامه دهید."
        )

    await state.set_state(SubtitleStates.sauto_waiting_en_decision)
    keyboard = smart_auto_missing_en_kb(False, non_en_candidates=non_en_candidates)
    text_value = "\n\n".join(en_note_parts)
    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(
            text_value[:4000],
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
    else:
        await call_or_msg.answer(
            text_value[:4000],
            reply_markup=keyboard,
            parse_mode="Markdown",
        )


@router.callback_query(SubtitleStates.sauto_waiting_en_decision, F.data.startswith("sauto_en:use_track:"))
async def cb_sauto_use_non_en_track(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    candidates = data.get("sauto_non_en_candidates", [])
    try:
        idx = int(call.data.rsplit(":", 1)[1])
        chosen = candidates[idx]
    except (ValueError, IndexError, TypeError):
        return await call.answer("⚠️ ترک انتخاب‌شده معتبر نیست.", show_alert=True)

    target_dir = Path(data["sauto_target_dir"])
    ep_tags = data.get("sauto_ep_tags", [])
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)

    plan_key = chosen["plan_key"]
    target_plan = next(
        (
            p for p in plans
            if (p.season_ep_tag if (p.is_series and p.season_ep_tag) else "MOVIE") == plan_key
        ),
        None,
    )
    if not target_plan:
        return await call.answer("⚠️ پلن مربوط به این قسمت پیدا نشد.", show_alert=True)

    await call.answer("⏳ در حال استخراج ترک انتخابی به عنوان زیرنویس انگلیسی...")
    try:
        extracted_en = await AutomationService.extract_specific_track_as_english_for_plan(
            plan=target_plan,
            video_path=Path(chosen["video_path"]),
            track_id=int(chosen["track_id"]),
            track_codec=str(chosen.get("codec") or ""),
        )
    except Exception as exc:
        logging.exception("Failed to extract non-EN/und track as EN")
        return await call.message.answer(
            f"❌ استخراج ترک `#{chosen['track_id']}` ناموفق بود:\n`{str(exc)[:300]}`",
            parse_mode="Markdown",
        )

    en_map = dict(data.get("sauto_final_en_map", {}) or {})
    en_map[plan_key] = str(extracted_en.resolve())
    await state.update_data(sauto_final_en_map=en_map)

    # بررسی مجدد؛ اگر همه قسمت‌ها تکمیل شده باشند خودکار به مرحله نهایی می‌رود
    await _check_english_sub_batch_step(call, state)


async def _prompt_final_automation_choices_step(
        call_or_msg: CallbackQuery | Message,
        state: FSMContext,
        plans: list[AutomationPlan],
        en_note: str = ""
):
    data = await state.get_data()
    selected_sources = dict(data.get("sauto_fullhd_source_map", {}) or {})
    for plan in plans:
        plan_key = plan.season_ep_tag if (plan.is_series and plan.season_ep_tag) else "MOVIE"
        selected_path = selected_sources.get(plan_key)
        if selected_path:
            selected_path = Path(selected_path)
            if selected_path.is_file():
                plan.fullhd_source_video = selected_path.resolve()
                plan.source_type = AutomationService.detect_source_type(plan.fullhd_source_video.name)

    ambiguous_plan = next(
        (
            plan for plan in plans
            if not plan.fullhd_source_video
            and len(plan.fullhd_source_candidates or []) > 1
            and not selected_sources.get(
                plan.season_ep_tag if (plan.is_series and plan.season_ep_tag) else "MOVIE"
            )
        ),
        None,
    )
    if ambiguous_plan:
        plan_key = (
            ambiguous_plan.season_ep_tag
            if (ambiguous_plan.is_series and ambiguous_plan.season_ep_tag)
            else "MOVIE"
        )
        candidates = [
            str(Path(item).resolve())
            for item in ambiguous_plan.fullhd_source_candidates
            if Path(item).is_file()
        ]
        await state.set_state(SubtitleStates.sauto_waiting_fullhd_source)
        await state.update_data(
            sauto_fhd_pending_key=plan_key,
            sauto_fhd_pending_candidates=candidates,
            sauto_fhd_en_note=en_note,
        )
        kb = InlineKeyboardBuilder()
        for index, candidate in enumerate(candidates[:20]):
            file_path = Path(candidate)
            label = f"🎬 {file_path.parent.name}: {file_path.name}"
            kb.row(
                InlineKeyboardButton(
                    text=label[:58],
                    callback_data=f"sauto_fhd:pick:{index}",
                )
            )
        kb.row(InlineKeyboardButton(text="❌ لغو", callback_data="menu:home"))
        candidate_lines = "\n".join(
            f"• <code>{html.escape(Path(item).name)}</code> — "
            f"<code>{html.escape(Path(item).parent.name)}</code>"
            for item in candidates[:20]
        )
        prompt = (
            "🎬 <b>چند فایل مناسب برای سورس FullHD هاردساب پیدا شد.</b>\n\n"
            f"عنوان/قسمت: <code>{html.escape(plan_key)}</code>\n"
            "لطفاً فایل اصلی موردنظر برای انکود و هاردساب را انتخاب کنید. "
            "ربات هیچ‌کدام را به‌صورت تصادفی انتخاب نمی‌کند.\n\n"
            + candidate_lines
        )
        if isinstance(call_or_msg, CallbackQuery):
            await call_or_msg.message.edit_text(
                prompt[:3900],
                reply_markup=kb.as_markup(),
                parse_mode="HTML",
            )
        else:
            await call_or_msg.answer(
                prompt[:3900],
                reply_markup=kb.as_markup(),
                parse_mode="HTML",
            )
        return

    avail_soft_quals = []
    for p in plans:
        for st in p.softsub_targets:
            if st.quality_folder_name not in avail_soft_quals:
                avail_soft_quals.append(st.quality_folder_name)

    server_defaults = await _detect_existing_automation_quality_defaults(plans)
    default_selected_soft = sorted(
        set(avail_soft_quals) & set(server_defaults["soft"]),
        key=str.casefold,
    )
    default_srt_hb = sorted(
        set(server_defaults["hard"]),
        key=lambda q: {"1080p": 1, "720p": 2, "480p": 3}.get(q, 9),
    )
    default_auto_upload = True
    default_include_en = bool(data.get("sauto_include_en", True))

    checked_roots = server_defaults["checked_roots"]
    unavailable_roots = server_defaults["unavailable_roots"]
    if checked_roots:
        remote_check_note = (
            "☁️ تیک‌های اولیه بر اساس پوشه‌ها/فایل‌های موجود در سرور مقصد تنظیم شده‌اند.\n"
        )
    else:
        remote_check_note = (
            "⚠️ پوشه مقصد در سرور قابل بررسی نبود؛ هیچ کیفیتی به‌صورت پیش‌فرض تیک نخورده است. "
            "می‌توانید کیفیت‌ها را دستی انتخاب کنید.\n"
        )
    if unavailable_roots and checked_roots:
        remote_check_note += (
            f"⚠️ دسترسی به {len(unavailable_roots)} مسیر مقصد برقرار نشد؛ "
            "برای آن مسیرها انتخاب پیش‌فرضی انجام نشد.\n"
        )

    await state.set_state(SubtitleStates.sauto_waiting_hb_qualities)
    await state.update_data(
        sauto_avail_soft_quals=avail_soft_quals,
        sauto_selected_soft_quals=default_selected_soft,
        sauto_hb_srt_qualities=default_srt_hb,
        sauto_auto_upload=default_auto_upload,
        sauto_review_timing=True,
        timing_subtitles={},
        timing_action=None,
        sauto_include_en=default_include_en,
    )

    fhd_list = [f"• `{p.season_ep_tag or 'فیلم'}`: `{p.fullhd_source_video.name}`" for p in plans if
                p.fullhd_source_video]
    fhd_block = "\n".join(fhd_list[:8]) if fhd_list else "_(فایل FullHD یافت نشد)_"

    text = (
        f"{en_note}\n\n"
        f"🎯 **مرحله نهایی اتوماسیون: انتخاب کیفیت‌های سافت‌ساب و هاردساب**\n\n"
        f"🎞 تعداد قسمت‌های آماده: **`{len(plans)}` مورد**\n"
        f"📂 پوشه‌های کیفیت خام موجود: `{', '.join(avail_soft_quals) or 'موردی یافت نشد'}`\n"
        f"🔥 **سورس هاردساب (`FullHD`):**\n{fhd_block}\n\n"
        f"{remote_check_note}\n"
        f"✅ پیش‌فرض SoftSub: `{', '.join(default_selected_soft) or 'هیچ‌کدام'}`\n"
        f"✅ پیش‌فرض HardSub: `{', '.join(default_srt_hb) or 'هیچ‌کدام'}`\n\n"
        "👇 در پنل زیر می‌توانید:\n"
        "1️⃣ مشخص کنید کدام **پوشه‌های کیفیت خام** سافت‌ساب شوند (`✅`).\n"
        "2️⃣ مشخص کنید کدام یک از **۳ کیفیت اصلی (`1080p`, `720p`, `480p`)** از روی فایل `FullHD` هاردساب شوند.\n"
        "3️⃣ مشخص کنید آیا **زیرنویس انگلیسی** به فایل‌های خروجی اضافه شود یا خیر:"
    )
    kb = smart_auto_final_selection_kb(
        available_softsub_qualities=avail_soft_quals,
        selected_softsub_qualities=set(default_selected_soft),
        selected_hardsub_srt=set(default_srt_hb),
        auto_upload=default_auto_upload,
        include_en=default_include_en,
    )

    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(text[:4000], reply_markup=kb, parse_mode="Markdown")
    else:
        await call_or_msg.answer(text[:4000], reply_markup=kb, parse_mode="Markdown")


@router.callback_query(SubtitleStates.sauto_waiting_hb_qualities, F.data.startswith("sauto_hbq:"))
async def cb_sauto_hb_quality_action(call: CallbackQuery, state: FSMContext):
    action = call.data.split(":", 1)[1]
    data = await state.get_data()
    avail_soft: list[str] = data.get("sauto_avail_soft_quals", [])
    sel_soft = set(data.get("sauto_selected_soft_quals", avail_soft))
    srt_set = set(data.get("sauto_hb_srt_qualities", []))
    auto_up = bool(data.get("sauto_auto_upload", True))
    review_timing = bool(data.get("sauto_review_timing", True))
    include_en = bool(data.get("sauto_include_en", True))

    if action.startswith("toggle_soft:"):
        idx = int(action.split(":")[1])
        if idx < len(avail_soft):
            q_name = avail_soft[idx]
            sel_soft.remove(q_name) if q_name in sel_soft else sel_soft.add(q_name)
    elif action == "all_soft":
        if len(sel_soft) == len(avail_soft):
            sel_soft.clear()
        else:
            sel_soft = set(avail_soft)
    elif action.startswith("toggle_srt:"):
        q = action.split(":")[1]
        srt_set.remove(q) if q in srt_set else srt_set.add(q)
    elif action == "all_srt":
        srt_set = {"1080p", "720p", "480p"}
    elif action == "no_srt":
        srt_set.clear()
    elif action == "toggle_en":
        include_en = not include_en
    elif action == "toggle_upload":
        auto_up = not auto_up
    elif action == "toggle_timing":
        review_timing = not review_timing
    elif action == "launch":
        return await _execute_smart_automation_batch(
            call, state, list(sel_soft), list(srt_set), auto_up, include_en=include_en
        )

    await state.update_data(
        sauto_selected_soft_quals=list(sel_soft),
        sauto_hb_srt_qualities=list(srt_set),
        sauto_auto_upload=auto_up,
        sauto_review_timing=review_timing,
        sauto_include_en=include_en,
    )
    await call.message.edit_reply_markup(
        reply_markup=smart_auto_final_selection_kb(
            available_softsub_qualities=avail_soft,
            selected_softsub_qualities=sel_soft,
            selected_hardsub_srt=srt_set,
            auto_upload=auto_up,
            review_timing=review_timing,
            include_en=include_en,
        )
    )


async def _review_next(
        call: CallbackQuery,
        state: FSMContext,
        candidates: list[tuple[str, Path, Path]],
        continuation: list,
        approved: list,
        offset: int = 0,
        plans: dict[str, AutomationPlan] | None = None,
) -> bool:
    plans = plans or {}
    data = await state.get_data()
    overrides = data.get("timing_subtitles", {})
    for episode, video, original in candidates:
        review_video = video.resolve()
        override = overrides.get(str(review_video))
        fa = Path(override) if override else original.resolve()
        if not original.is_file():
            continue
        plan = plans.get(episode)
        base_dir = plan.base_dir if plan else review_base_dir(video)
        effective_offset = 0 if override else offset
        signature = [episode, str(review_video), review_video.stat().st_mtime_ns,
                     str(fa), fa.stat().st_mtime_ns, effective_offset]
        if signature in approved:
            continue
        token = uuid.uuid4().hex[:12]
        if not data.get("timing_action"):
            await call.answer()
        await state.set_state(SubtitleStates.reviewing_timing)
        await state.update_data(timing_token=token, timing_approved=approved,
                                timing_current=signature, timing_action=continuation,
                                timing_original=str(original.resolve()))
        title = plan.series_title if plan else AutomationService.format_clean_title(video.stem)
        label = f"{title} · {episode}" if episode != "MOVIE" else title
        header = (
            "⏱ <b>بررسی هماهنگی زیرنویس فارسی</b>\n"
            f"{html.escape(label[:120])}  ·  {html.escape(review_video.name)}\n"
            f"🎞 <b>مدت ویدیو:</b> <code>{await MKVService.playback_duration(review_video)}</code>\n"
            f"<b>زیرنویس فارسی</b>  ·  <code>{html.escape(fa.name[:120])}</code>"
        )
        await call.message.edit_text(f"{header}\n\nدر حال آماده‌سازی نمونه‌ها…", parse_mode="HTML")
        try:
            selected_en = (data.get("sauto_final_en_map", {}).get(episode) if plan
                           else data.get("en_sub_path"))
            sidecar = _local_english_for_video(video)
            if selected_en and (not sidecar or not sidecar.stem.casefold().startswith(video.stem.casefold() + ".")):
                sidecar = Path(selected_en)
            report, persian, english = await sample_report(
                base_dir,
                episode if episode != "MOVIE" else None,
                [target.raw_video for target in plan.softsub_targets] if plan else [review_video],
                fa,
                effective_offset,
                preferred_video=plan.fullhd_source_video if plan else None,
                review_video=review_video,
                english_sidecar=sidecar,
            )
        except (OSError, ValueError):
            logging.exception("Could not sample %s", fa)
            report = "⚠️ خواندن نمونه‌ها ممکن نشد. زیرنویس را روی ویدیو بررسی کنید."
            persian, english = [], []
        choices = []
        for prev_ep, prev_video, _, prev_fa, stamp, _ in reversed(approved):
            if (prev_ep == episode and prev_video != str(review_video)
                    and overrides.get(prev_video) == prev_fa and prev_fa != str(fa)
                    and prev_fa not in choices and Path(prev_fa).is_file()
                    and Path(prev_fa).stat().st_mtime_ns == stamp):
                choices.append(prev_fa)
        await state.update_data(timing_lines=[persian, english], timing_header=header,
                                timing_choices=choices)
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ تأیید زمان‌بندی و ادامه", callback_data=f"timing:yes:{token}")
        for idx, path in enumerate(choices):
            kb.button(text=f"♻️ استفاده از سینک قبلی · {Path(path).name[-36:]}",
                      callback_data=f"timing:use{idx}:{token}")
        if override:
            kb.button(text="↩️ بازگشت به زیرنویس اولیه", callback_data=f"timing:original:{token}")
        if persian and english:
            kb.button(text="🔄 سینک با انتخاب دو دیالوگ", callback_data=f"timing:sync:{token}")
        kb.button(text="✏️ توقف برای اصلاح زیرنویس", callback_data=f"timing:no:{token}")
        kb.adjust(1)
        await call.message.edit_text(
            f"{header}\n\n{report}\n\nاگر معنی و زمان دیالوگ‌ها هماهنگ است، ادامه را بزنید.",
            parse_mode="HTML", reply_markup=kb.as_markup())
        return True
    return False


@router.callback_query(SubtitleStates.reviewing_timing, F.data.startswith("timing:"))
async def cb_review_timing(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    if len(parts) != 3:
        return await call.answer("درخواست بررسی نامعتبر است.")
    _, decision, token = parts
    data = await state.get_data()
    if token != data.get("timing_token"):
        return await call.answer("این بررسی دیگر فعال نیست.")
    approved = data["timing_approved"]
    _, video, video_stamp, fa, fa_stamp, offset = data["timing_current"]
    persian, english = data["timing_lines"]
    reuse = re.fullmatch(r"use([0-9]+)", decision)
    if reuse or decision == "original":
        overrides = dict(data.get("timing_subtitles", {}))
        if reuse:
            idx = int(reuse[1])
            choices = data.get("timing_choices", [])
            if idx >= len(choices) or not Path(choices[idx]).is_file():
                return await call.answer("این زیرنویس در دسترس نیست.")
            overrides[video] = choices[idx]
        else:
            overrides.pop(video, None)
        await state.update_data(timing_subtitles=overrides)
    elif decision not in {"sync", "yes", "no", "back"}:
        match = re.fullmatch(r"(fa|en)([0-9])", decision)
        if not match or int(match[2]) >= len(persian if match[1] == "fa" else english):
            return await call.answer("شمارهٔ خط معتبر نیست.")
    if decision == "sync" or decision.startswith("fa"):
        pick_en = decision.startswith("fa")
        next_token = uuid.uuid4().hex[:12]
        kb = InlineKeyboardBuilder()
        sections = [data["timing_header"]]
        for language, cues in (("فارسی", persian), ("انگلیسی", english)):
            lines = [f"<b>{language}</b>"]
            for idx, (start, _, line) in enumerate(cues, 1):
                time = SubtitleService._ms_to_srt_time(start)
                lines.append(f"{idx}. <code>{time}</code>  {html.escape(line[:125])}")
            sections.append("\n".join(lines))
        if pick_en:
            idx = int(decision[2:])
            sections.append(f"خط فارسی {idx + 1} انتخاب شد. خط انگلیسی متناظر را انتخاب کنید.")
        else:
            sections.append("ابتدا شمارهٔ خط فارسی را انتخاب کنید.")
        for idx in range(len(english if pick_en else persian)):
            prefix = "en" if pick_en else "fa"
            kb.button(text=str(idx + 1), callback_data=f"timing:{prefix}{idx}:{next_token}")
        kb.adjust(5)
        kb.row(InlineKeyboardButton(text="بازگشت به بررسی", callback_data=f"timing:back:{next_token}"))
        await state.update_data(timing_token=next_token, timing_fa_index=int(decision[2:]) if pick_en else None)
        await call.answer()
        return await call.message.edit_text("\n\n".join(sections), parse_mode="HTML", reply_markup=kb.as_markup())
    if decision.startswith("en"):
        if data.get("timing_fa_index") is None:
            return await call.answer("ابتدا خط فارسی را انتخاب کنید.")
        shift = offset + english[int(decision[2:])][0] - persian[data["timing_fa_index"]][0]
        try:
            if Path(fa).stat().st_mtime_ns == fa_stamp and Path(video).stat().st_mtime_ns == video_stamp:
                output = save_aligned_subtitle(Path(fa), Path(data["timing_original"]), Path(video), shift)
                await state.update_data(timing_subtitles={**data.get("timing_subtitles", {}), video: str(output)})
        except (OSError, ValueError):
            logging.exception("Could not save aligned subtitle for %s", video)
            return await call.answer("ذخیرهٔ زیرنویس ممکن نشد. مسیر فایل را بررسی کنید.", show_alert=True)
    elif decision == "yes":
        approved = [*approved, data["timing_current"]]
    elif decision == "no":
        await state.clear()
        await call.answer()
        return await call.message.edit_text("عملیات متوقف شد. پس از اصلاح زیرنویس دوباره شروع کنید.",
                                            reply_markup=main_menu_kb())
    await state.update_data(timing_token=None)
    action = data["timing_action"]
    await call.answer()
    if action[0] == "smart":
        return await _execute_smart_automation_batch(call, state, *action[1:], approved=approved)
    return await _schedule_subtitle_jobs(call, state, action[1], approved=approved)


async def _upload_reviewed_copy(source: Path, remote_dir: str, *, filename: str,
                                server_id=None, progress_callback=None):
    # Keep the original file available to other queued qualities and retries.
    with TemporaryDirectory() as folder:
        staged = Path(folder) / Path(filename).name
        if staged.suffix.lower() == ".srt" and source.suffix.lower() in (".ass", ".ssa"):
            SubtitleService.convert_ass_to_srt_file(source, staged)
        else:
            shutil.copyfile(source, staged)
        return await CuteFTPService.upload_path(
            staged, remote_dir, server_id=server_id, progress_callback=progress_callback,
            preserve_filename=True,
        )


async def _execute_smart_automation_batch(
        call: CallbackQuery,
        state: FSMContext,
        selected_soft_qualities: list[str],
        selected_hb_srt: list[str],
        auto_upload: bool,
        include_en: bool = True,
        approved=None,
):
    data = await state.get_data()
    target_dir = Path(data["sauto_target_dir"])
    ep_tags = data.get("sauto_ep_tags", [])
    fa_map: dict[str, str] = data.get("sauto_final_fa_map", {})
    en_map: dict[str, str] = data.get("sauto_final_en_map", {})
    server_id = str(data.get("sauto_server_id") or "").strip() or None
    brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")

    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    selected_sources = dict(data.get("sauto_fullhd_source_map", {}) or {})
    for plan in plans:
        plan_key = plan.season_ep_tag if (plan.is_series and plan.season_ep_tag) else "MOVIE"
        source_path = selected_sources.get(plan_key)
        if source_path and Path(source_path).is_file():
            plan.fullhd_source_video = Path(source_path).resolve()
            plan.source_type = AutomationService.detect_source_type(plan.fullhd_source_video.name)
    selected_soft_set = set(selected_soft_qualities)
    candidates = []
    review_plans = {}
    for plan in plans:
        key = plan.season_ep_tag if plan.is_series and plan.season_ep_tag else "MOVIE"
        if key in fa_map:
            review_plans[key] = plan
            videos = [st.raw_video for st in plan.softsub_targets if st.quality_folder_name in selected_soft_set]
            if selected_hb_srt and plan.fullhd_source_video:
                videos.append(plan.fullhd_source_video)
            candidates.extend((key, vid, Path(fa_map[key])) for vid in videos)
    action = ["smart", selected_soft_qualities, selected_hb_srt, auto_upload, include_en]
    review_timing = data.get("sauto_review_timing", True)
    if review_timing and await _review_next(call, state, candidates, action, approved or [], plans=review_plans):
        return
    batch_id = uuid.uuid4().hex[:10]
    batch_tasks = []
    skipped_items: list[str] = []
    aligned = data.get("timing_subtitles", {}) if review_timing else {}

    for plan in plans:
        key = plan.season_ep_tag if (plan.is_series and plan.season_ep_tag) else "MOVIE"
        fa_sub = Path(fa_map[key]) if key in fa_map else None
        en_sub = (
            (Path(en_map[key]) if key in en_map else plan.existing_en_sub)
            if include_en
            else None
        )

        fa_validation_error = ""
        if fa_sub is not None:
            try:
                fa_sub = MKVService.validate_subtitle_file(fa_sub, "زیرنویس فارسی")
            except (OSError, ValueError) as exc:
                fa_validation_error = str(exc)
                fa_sub = None
        if en_sub is not None:
            try:
                en_sub = MKVService.validate_subtitle_file(en_sub, "زیرنویس انگلیسی")
            except (OSError, ValueError) as exc:
                logging.warning("Skipping invalid English subtitle for %s: %s", key, exc)
                en_sub = None

        if not fa_sub or not fa_sub.exists():
            detail = f" علت: {fa_validation_error}" if fa_validation_error else ""
            skipped_items.append(
                f"{key}: زیرنویس فارسی معتبر پیدا نشد؛ SoftSub/HardSub این مورد اجرا نشد.{detail}"
            )
            continue

        if auto_upload:
            folders = {st.raw_video.resolve(): st.quality_folder_name for st in plan.softsub_targets}
            reviewed = [
                (vid, folders.get(vid.resolve(), vid.parent.name), Path(aligned[str(vid.resolve())]))
                for episode, vid, _ in candidates
                if episode == key and str(vid.resolve()) in aligned
            ]
            uploads = reviewed_uploads(fa_sub, reviewed)
            if plan.category == "Anime" and fa_sub.suffix.lower() in (".ass", ".ssa"):
                for filename, source in list(uploads.items()):
                    srt = fa_sub.with_name(filename).with_suffix(".srt")
                    if source != fa_sub:
                        uploads[srt.name] = source
                    elif srt.is_file():
                        uploads[srt.name] = srt

            r_dir_fa = AutomationService.compute_server_remote_dir_for_local_path(fa_sub)
            for filename, source in uploads.items():
                staged = filename != source.name
                subtitle_task = await queue_engine.add_task(
                    "upload",
                    f"AutoUpload Sub [{r_dir_fa}]: {filename}",
                    _upload_reviewed_copy if staged else CuteFTPService.upload_path,
                    source,
                    r_dir_fa,
                    server_id=server_id,
                    batch_id=batch_id,
                    notify_completion=False,
                    **({"filename": filename} if staged else {"preserve_filename": bool(reviewed)}),
                )
                batch_tasks.append(subtitle_task)

            if include_en and en_sub and en_sub.exists() and plan.category != "Anime":
                r_dir_en = AutomationService.compute_server_remote_dir_for_local_path(en_sub)
                en_task = await queue_engine.add_task(
                    "upload",
                    f"AutoUpload Sub [{r_dir_en}]: {en_sub.name}",
                    CuteFTPService.upload_path,
                    en_sub,
                    r_dir_en,
                    server_id=server_id,
                    batch_id=batch_id,
                    skip_identical=True,
                    notify_completion=False,
                )
                batch_tasks.append(en_task)

        for st in plan.softsub_targets:
            if st.quality_folder_name not in selected_soft_set:
                continue
            st.output_dir.mkdir(parents=True, exist_ok=True)
            soft_task = await queue_engine.add_task(
                "mkvtoolnix",
                f"SoftSub [{st.quality_folder_name}]: {st.output_file.name}",
                AutomationService.run_softsub_and_optional_upload,
                st.raw_video,
                st.output_file,
                Path(aligned.get(str(st.raw_video.resolve()), fa_sub)),
                en_sub,
                brand,
                auto_upload,
                server_id=server_id,
                keep_old_subs=include_en,
                batch_id=batch_id,
                notify_completion=False,
            )
            batch_tasks.append(soft_task)

        hardsub_targets = AutomationService.build_hardsub_targets(plan, selected_hb_srt)
        if selected_hb_srt and not plan.fullhd_source_video:
            skipped_items.append(
                f"{key}: سورس FullHD موجود نیست؛ HardSub انتخاب‌شده اجرا نشد."
            )

        for ht in hardsub_targets:
            ht.output_dir.mkdir(parents=True, exist_ok=True)
            hard_task = await queue_engine.add_task(
                "handbrake",
                f"HardSub [{ht.quality_tag}]: {ht.output_file.name}",
                AutomationService.run_hardsub_or_encode_and_optional_upload,
                ht,
                Path(aligned.get(str(ht.source_video.resolve()), fa_sub)),
                en_sub,
                brand,
                auto_upload,
                timing_reviewed=str(ht.source_video.resolve()) in aligned,
                server_id=server_id,
                batch_id=batch_id,
                notify_completion=False,
            )
            batch_tasks.append(hard_task)

        if (
                not any(st.quality_folder_name in selected_soft_set for st in plan.softsub_targets)
                and not selected_hb_srt
        ):
            skipped_items.append(
                f"{key}: هیچ کیفیت SoftSub یا HardSub برای اجرا انتخاب/موجود نبود."
            )

    await state.clear()
    await state.update_data(current_dir=str(target_dir))

    title_str = plans[0].series_title if plans else target_dir.name
    initial_report = _build_automation_batch_status_text(
        title=title_str,
        tasks=batch_tasks,
        skipped_items=skipped_items,
        auto_upload=auto_upload,
        final=not bool(batch_tasks),
    )

    status_message = await call.message.edit_text(
        initial_report,
        reply_markup=_automation_batch_status_markup(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )

    if batch_tasks:
        monitor_task = asyncio.create_task(
            _watch_smart_automation_batch(
                status_message=status_message,
                batch_id=batch_id,
                title=title_str,
                initial_tasks=batch_tasks,
                skipped_items=skipped_items,
                auto_upload=auto_upload,
                remote_root_path=AutomationService.compute_server_remote_dir_for_local_path(target_dir),
            ),
            name=f"automation-status-{batch_id}",
        )
        _ACTIVE_AUTOMATION_MONITORS.add(monitor_task)
        monitor_task.add_done_callback(_release_automation_monitor)



@router.callback_query(SubtitleStates.sauto_waiting_en_decision, F.data == "sauto_en:auto_extract")
@router.callback_query(SubtitleStates.sauto_waiting_en_decision, F.data == "sauto_en:extract")
async def cb_sauto_extract_en(call: CallbackQuery, state: FSMContext):
    # Compatibility for older Telegram messages: do not extract in Smart Automation.
    try:
        await call.answer(
            "استخراج EN از Smart Automation حذف شده و فقط بعد از دانلود FullHD انجام می‌شود.",
            show_alert=True,
        )
    except Exception:
        pass

    data = await state.get_data()
    target_dir_value = data.get("sauto_target_dir")
    if not target_dir_value:
        return
    target_dir = Path(target_dir_value)
    ep_tags = data.get("sauto_ep_tags", [])
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    en_map = dict(data.get("sauto_final_en_map", {}) or {})
    await state.update_data(sauto_final_en_map=en_map)
    await _prompt_final_automation_choices_step(
        call,
        state,
        plans,
        en_note=(
            "⏭ استخراج زیرنویس انگلیسی در اتوماسیون انجام نشد؛ "
            "در صورت دانلود FullHD، استخراج و آپلود EN در مرحله پسادانلود انجام می‌شود."
        ),
    )


@router.callback_query(SubtitleStates.sauto_waiting_en_decision, F.data == "sauto_en:upload")
async def cb_sauto_upload_en_ask(call: CallbackQuery, state: FSMContext):
    await state.set_state(SubtitleStates.sauto_waiting_en_upload)
    await call.message.edit_text(
        "📤 می‌توانید زیرنویس‌های انگلیسی همه قسمت‌ها را یک‌جا به‌صورت آلبوم فایل ارسال کنید. نام هر فایل باید تگ قسمت مثل E01 یا S02E01 را داشته باشد تا خودکار مرتب شود:",
        reply_markup=skip_or_cancel_kb("sauto_en:skip"),
        parse_mode="Markdown"
    )


async def _process_sauto_en_sub_messages(messages: list[Message], state: FSMContext):
    message = messages[0]
    data = await state.get_data()
    target_dir_value = data.get("sauto_target_dir")
    if not target_dir_value:
        logging.error(
            "Smart automation launch rejected: FSM data is missing sauto_target_dir; "
            "user_id=%s chat_id=%s state=%s data_keys=%s",
            call.from_user.id if call.from_user else None,
            call.message.chat.id if call.message else None,
            await state.get_state(),
            sorted(data.keys()),
        )
        await call.answer(
            "اطلاعات مسیر اجرای اتوماسیون منقضی یا ناقص شده است. لطفاً فرایند اتوماسیون را از ابتدا شروع کنید.",
            show_alert=True,
        )
        if call.message:
            try:
                await call.message.answer(
                    "⚠️ اجرای اتوماسیون آغاز نشد؛ اطلاعات پوشه مبدأ در حافظه موقت موجود نیست. "
                    "برای جلوگیری از پردازش یا آپلود در مسیر اشتباه، عملیات متوقف شد. "
                    "لطفاً اتوماسیون را دوباره از ابتدا اجرا کنید."
                )
            except Exception:
                logging.exception("Could not notify user about expired smart automation state")
        return

    target_dir = Path(target_dir_value)
    if not target_dir.exists() or not target_dir.is_dir():
        logging.error(
            "Smart automation launch rejected: target directory is unavailable: %s",
            target_dir,
        )
        await call.answer(
            "پوشه مبدأ دیگر در دسترس نیست. لطفاً اتوماسیون را از ابتدا اجرا کنید.",
            show_alert=True,
        )
        return

    ep_tags = data.get("sauto_ep_tags", [])
    fa_map: dict[str, str] = data.get("sauto_final_fa_map", {})
    en_map: dict[str, str] = data.get("sauto_final_en_map", {})

    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    if not plans:
        return await message.answer("❌ برای این مسیر، پلن اتوماسیون معتبری پیدا نشد.")

    en_dir = plans[0].en_sub_dest_dir
    try:
        en_candidates, batch_root = await _collect_subtitle_documents(messages, en_dir)
    except Exception as exc:
        return await message.answer(f"❌ دریافت زیرنویس‌های انگلیسی ناموفق بود: {html.escape(str(exc))}")

    fallback_season = AutomationService.extract_season_num_from_dir(plans[0].base_dir)
    en_candidates.sort(key=lambda item: _subtitle_episode_sort_key(item, fallback_season))
    matched_en = AutomationService.match_subtitles_to_episodes(plans, en_candidates)

    if len(plans) == 1 and len(en_candidates) == 1 and not matched_en:
        only_key = plans[0].season_ep_tag if (plans[0].is_series and plans[0].season_ep_tag) else "MOVIE"
        matched_en[only_key] = en_candidates[0]

    persisted_en = _persist_matched_subtitles(matched_en, en_dir, batch_root)
    for key, chosen_en in persisted_en.items():
        fa_sub_p = Path(fa_map[key]) if key in fa_map and Path(fa_map[key]).exists() else None
        if fa_sub_p:
            en_filename = re.sub(r"\.FA(\.[^.]+)$", r".EN\1", fa_sub_p.name, flags=re.IGNORECASE)
            if en_filename == fa_sub_p.name:
                en_filename = f"{fa_sub_p.stem}.EN{chosen_en.suffix}"
        else:
            en_filename = chosen_en.name

        final_en = en_dir / en_filename
        if chosen_en.exists() and chosen_en.resolve() != final_en.resolve():
            if final_en.exists():
                final_en.unlink(missing_ok=True)
            chosen_en.rename(final_en)
            chosen_en = final_en

        if chosen_en.suffix.lower() == ".srt":
            SubtitleService.normalize_srt_utf8(chosen_en)
        en_map[key] = str(chosen_en.resolve())

    await state.update_data(sauto_final_en_map=en_map)
    unmatched_count = len(en_candidates) - len(persisted_en)
    unmatched_note = (
        f" موارد بدون تطبیق با Eyy: {unmatched_count}."
        if unmatched_count > 0
        else ""
    )
    await _prompt_final_automation_choices_step(
        message,
        state,
        plans,
        en_note=(
            f"✅ تعداد {len(persisted_en)} زیرنویس انگلیسی از مجموع {len(en_candidates)} فایل "
            f"بر اساس Eyy مرتب و به قسمت متناظر وصل شد.{unmatched_note}"
        ),
    )


@router.message(SubtitleStates.sauto_waiting_en_upload, F.document)
async def handle_sauto_en_upload(message: Message, state: FSMContext):
    if await _queue_sauto_subtitle_album(message, state, "EN"):
        return
    await _process_sauto_en_sub_messages([message], state)


@router.callback_query(F.data == "sauto_en:skip")
async def cb_sauto_skip_en(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    target_dir = Path(data["sauto_target_dir"])
    ep_tags = data.get("sauto_ep_tags", [])
    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, ep_tags)
    await _prompt_final_automation_choices_step(call, state, plans, en_note="⏭ ادامه بدون زیرنویس انگلیسی جدید.")


async def _detect_existing_automation_quality_defaults(
        plans: list[AutomationPlan],
) -> dict[str, Any]:
    """
    کیفیت‌هایی را پیش‌فرض انتخاب می‌کند که خروجی متناظرشان در مقصد FTP وجود دارد.

    Series/Anime:
      - SoftSub: پوشه‌هایی مثل 1080p-EBTV-SoftSub
      - HardSub: پوشه‌هایی مثل 1080p-HardSub

    Movies:
      - چون همه خروجی‌های SoftSub و HardSub داخل یک پوشه مشترک قرار می‌گیرند،
        نام فایل‌های موجود در پوشه بررسی می‌شود تا کیفیت دقیق تشخیص داده شود.
    """
    selected_soft: set[str] = set()
    selected_hard: set[str] = set()
    checked_roots: set[str] = set()
    unavailable_roots: list[str] = []
    remote_cache: dict[str, dict] = {}

    async def inspect(path: str) -> dict:
        key = path.casefold()
        if key not in remote_cache:
            try:
                remote_cache[key] = await CuteFTPService.inspect_remote_dir(path)
            except Exception as exc:
                logging.warning("Could not inspect automation output folder %s: %s", path, exc)
                remote_cache[key] = {"exists": False, "dirs": [], "files": []}
        return remote_cache[key]

    hard_qualities = ("1080p", "720p", "480p")

    for plan in plans:
        remote_root = AutomationService.compute_server_remote_dir_for_local_path(plan.base_dir)
        root_info = await inspect(remote_root)

        if not root_info.get("exists"):
            if remote_root not in unavailable_roots:
                unavailable_roots.append(remote_root)
            continue

        checked_roots.add(remote_root)
        remote_dirs = {
            str(name).strip().casefold()
            for name in root_info.get("dirs", [])
            if str(name).strip()
        }

        if plan.is_series:
            # در سریال و انیمه هر کیفیت خروجی پوشه مستقل دارد.
            for target in plan.softsub_targets:
                remote_output_dir = AutomationService.compute_server_remote_dir_for_local_path(
                    target.output_dir
                ).rsplit("/", 1)[-1].casefold()
                if remote_output_dir in remote_dirs:
                    selected_soft.add(target.quality_folder_name)

            for quality in hard_qualities:
                expected_dir = f"{quality}-HardSub".casefold()
                if plan.fullhd_source_video and expected_dir in remote_dirs:
                    selected_hard.add(quality)
            continue

        # فیلم سینمایی: همه خروجی‌ها داخل SoftSub/Hardsub هستند؛ فایل‌ها کیفیت را مشخص می‌کنند.
        if "softsub" in remote_dirs:
            soft_remote_path = f"{remote_root.rstrip('/')}/SoftSub"
            soft_info = await inspect(soft_remote_path)
            existing_soft_files = {
                str(name).casefold()
                for name in soft_info.get("files", [])
            }
            if soft_info.get("exists"):
                for target in plan.softsub_targets:
                    if target.output_file.name.casefold() in existing_soft_files:
                        selected_soft.add(target.quality_folder_name)

        if plan.fullhd_source_video and "hardsub" in remote_dirs:
            hard_remote_path = f"{remote_root.rstrip('/')}/Hardsub"
            hard_info = await inspect(hard_remote_path)
            existing_hard_files = list(hard_info.get("files", []))
            for quality in hard_qualities:
                quality_pattern = re.compile(
                    rf"(?<![a-z0-9]){re.escape(quality)}(?![a-z0-9])",
                    flags=re.IGNORECASE,
                )
                if any(quality_pattern.search(str(name)) for name in existing_hard_files):
                    selected_hard.add(quality)

    return {
        "soft": selected_soft,
        "hard": selected_hard,
        "checked_roots": sorted(checked_roots),
        "unavailable_roots": unavailable_roots,
    }



@router.callback_query(SubtitleStates.sauto_waiting_fullhd_source, F.data.startswith("sauto_fhd:pick:"))
async def cb_sauto_pick_fullhd_source(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    candidates = data.get("sauto_fhd_pending_candidates", [])
    try:
        index = int(call.data.rsplit(":", 1)[1])
        selected_path = Path(candidates[index]).resolve()
    except (ValueError, IndexError, TypeError):
        return await call.answer("فایل انتخاب‌شده معتبر نیست.", show_alert=True)

    if not selected_path.is_file():
        return await call.answer("فایل انتخاب‌شده دیگر در Workspace وجود ندارد.", show_alert=True)

    plan_key = str(data.get("sauto_fhd_pending_key") or "MOVIE")
    source_map = dict(data.get("sauto_fullhd_source_map", {}) or {})
    source_map[plan_key] = str(selected_path)
    await state.update_data(sauto_fullhd_source_map=source_map)

    target_dir = Path(data["sauto_target_dir"])
    plans = await AutomationService.analyze_multi_episodes_plan(
        target_dir,
        data.get("sauto_ep_tags", []),
    )
    await call.answer("سورس FullHD انتخاب شد.")
    await _prompt_final_automation_choices_step(
        call,
        state,
        plans,
        en_note=str(data.get("sauto_fhd_en_note") or ""),
    )



def _automation_batch_status_markup():
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📊 مشاهده صف کامل", callback_data="menu:queues"),
        InlineKeyboardButton(text="📂 فایل‌منیجر", callback_data="menu:file_mgr"),
    )
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))
    return kb.as_markup()


def _build_automation_batch_status_text(
        title: str,
        tasks: list,
        skipped_items: list[str],
        auto_upload: bool,
        final: bool = False,
        destination_folder_urls: list[dict[str, str]] | None = None,
) -> str:
    """Build a compact HTML summary for the initial and final batch messages."""
    done = [t for t in tasks if t.is_finished and "خطا" not in str(t.status) and "لغو" not in str(t.status)]
    failed = [t for t in tasks if "خطا" in str(t.status)]
    cancelled = [t for t in tasks if "لغو" in str(t.status)]
    running = [
        t for t in tasks
        if not t.is_finished and ("اجرا" in str(t.status) or t.running_asyncio_task is not None)
    ]
    pending = [t for t in tasks if not t.is_finished and t not in running]

    if final:
        stage = "✅ اجرای مراحل ثبت‌شده به پایان رسید"
    elif any(t.queue_type == "upload" for t in running):
        stage = "☁️ مرحله جاری: آپلود به سرور"
    elif any(t.queue_type == "handbrake" for t in running):
        stage = "🔥 مرحله جاری: پردازش HardSub"
    elif any(t.queue_type == "mkvtoolnix" for t in running):
        stage = "📎 مرحله جاری: پردازش SoftSub"
    elif pending:
        stage = "⏳ مرحله جاری: انتظار در صف پردازش"
    else:
        stage = "🧾 مراحل در صف ثبت شده‌اند"

    lines = [
        f"🎬 <b>{'نتیجه نهایی اتوماسیون' if final else 'اتوماسیون در صف قرار گرفت'}: {html.escape(title)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📍 <b>{stage}</b>",
        f"☁️ آپلود خودکار: {'فعال' if auto_upload else 'غیرفعال'}",
        "",
        (
            f"✅ تکمیل‌شده: <b>{len(done)}</b>  |  "
            f"⚙️ در حال اجرا: <b>{len(running)}</b>  |  "
            f"⏳ منتظر: <b>{len(pending)}</b>"
        ),
        f"❌ خطا: <b>{len(failed)}</b>  |  🛑 لغوشده: <b>{len(cancelled)}</b>",
        "",
        "<b>وضعیت مراحل:</b>",
    ]

    for queue_type, label in (
        ("mkvtoolnix", "📎 SoftSub"),
        ("handbrake", "🔥 HardSub"),
        ("upload", "☁️ Upload"),
    ):
        subset = [t for t in tasks if t.queue_type == queue_type]
        if not subset:
            continue
        subset_done = sum(
            1 for t in subset
            if t.is_finished and "خطا" not in str(t.status) and "لغو" not in str(t.status)
        )
        subset_failed = sum(
            1 for t in subset
            if "خطا" in str(t.status) or "لغو" in str(t.status)
        )
        lines.append(
            f"• {label}: <b>{subset_done}/{len(subset)}</b> تکمیل"
            + (f" | <b>{subset_failed}</b> ناموفق" if subset_failed else "")
        )

    if final:
        if destination_folder_urls:
            lines.extend(["", "📂 <b>پوشه اصلی فایل‌ها روی سرور مقصد:</b>"])
            for item in destination_folder_urls[:4]:
                name = html.escape(str(item.get("name") or "سرور مقصد"))
                url = html.escape(str(item.get("url") or ""), quote=True)
                if url:
                    lines.append(f'• <a href="{url}">{name} — باز کردن پوشه</a>')
        if not tasks:
            lines.extend(["", "ℹ️ <b>هیچ عملیات اجرایی در صف ثبت نشد.</b>"])
        elif failed or cancelled:
            lines.extend(["", "⚠️ <b>اتوماسیون با موارد ناموفق/لغوشده پایان یافت.</b>"])
        else:
            lines.extend(["", "🎉 <b>تمام عملیات ثبت‌شده با موفقیت تکمیل شدند.</b>"])

    if tasks:
        lines.extend(["", "<b>فایل‌ها و عملیات:</b>"])
        for task in tasks[:14]:
            status = str(task.status)
            if "خطا" in status:
                icon, detail = "❌", f"خطا: {str(task.error or task.progress)[:65]}"
            elif "لغو" in status:
                icon, detail = "🛑", "لغو شد"
            elif task.is_finished:
                icon, detail = "✅", "تکمیل شد"
            elif task in running:
                icon, detail = "⚙️", str(task.progress or "در حال اجرا")[:65]
            else:
                icon, detail = "⏳", "در انتظار"
            lines.append(
                f"{icon} <code>#{html.escape(str(task.task_id))} "
                f"{html.escape(str(task.title)[:90])}</code> — "
                f"<i>{html.escape(detail)}</i>"
            )
        if len(tasks) > 14:
            lines.append(f"<i>... و {len(tasks) - 14} عملیات دیگر</i>")

    if skipped_items:
        lines.extend(["", "<b>انجام‌نشده / ردشده:</b>"])
        for item in skipped_items[:6]:
            lines.append(f"▫️ {html.escape(item[:150])}")
        if len(skipped_items) > 6:
            lines.append(f"<i>... و {len(skipped_items) - 6} مورد دیگر</i>")

    # Keep complete HTML lines and the mandatory destination links/status within Telegram's limit.
    rendered_lines: list[str] = []
    total_length = 0
    for line in lines:
        line_length = len(line) + (1 if rendered_lines else 0)
        if total_length + line_length > 3900:
            break
        rendered_lines.append(line)
        total_length += line_length
    return "\n".join(rendered_lines)

async def _watch_smart_automation_batch(
    status_message: Message,
    batch_id: str,
    title: str,
    initial_tasks: list,
    skipped_items: list[str],
    auto_upload: bool,
    remote_root_path: str | None = None,
):
    """
    The caller sends the initial status. This watcher sends no periodic
    progress messages and delivers one final summary once all batch tasks end.
    """
    known_tasks = {task.task_id: task for task in initial_tasks}
    stable_completed_cycles = 0

    while True:
        for task in list(queue_engine.tasks.values()):
            if getattr(task, "batch_id", None) == batch_id:
                known_tasks[task.task_id] = task

        tasks = list(known_tasks.values())
        is_complete = bool(tasks) and all(task.is_finished for task in tasks)
        stable_completed_cycles = stable_completed_cycles + 1 if is_complete else 0

        if stable_completed_cycles >= 2:
            destination_folder_urls: list[dict[str, str]] = []
            if remote_root_path:
                try:
                    remote_results = await CuteFTPService.inspect_remote_dir_all(remote_root_path)
                    for item in remote_results:
                        public_url = str(item.get("public_url") or "").strip()
                        if item.get("exists") and public_url:
                            destination_folder_urls.append({
                                "name": str(item.get("server_name") or item.get("server_id") or "سرور مقصد"),
                                "url": public_url.rstrip("/") + "/",
                            })
                except Exception:
                    logging.exception("Could not resolve automation folder URL for %s", remote_root_path)

            final_report = _build_automation_batch_status_text(
                title=title,
                tasks=tasks,
                skipped_items=skipped_items,
                auto_upload=auto_upload,
                final=True,
                destination_folder_urls=destination_folder_urls,
            )
            try:
                await status_message.answer(
                    final_report,
                    reply_markup=_automation_batch_status_markup(),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Exception:
                logging.exception("Could not send final automation report for batch %s", batch_id)
            return

        await asyncio.sleep(3)


# وضعیت‌هایی که خودشان منتظر دریافت فایل زیرنویس در یک مرحله خاص هستند
_EXPLICIT_SUB_UPLOAD_STATES = {
    SubtitleStates.sauto_waiting_fa_sub.state,
    SubtitleStates.sauto_waiting_en_upload.state,
    SubtitleStates.waiting_fa_subtitle.state,
    SubtitleStates.waiting_en_subtitle.state,
    "MainStates:waiting_target_folder_sub_file",
    SubtitleStates.waiting_incoming_subtitle_search.state,
    SubtitleStates.waiting_incoming_subtitle_folder_reference.state,
}


def _incoming_subtitle_episode_tags(sub_files: list[Path], target_dir: Path) -> list[str]:
    fallback_season = AutomationService.extract_season_num_from_dir(target_dir)
    tags = {
        ep
        for sub_file in sub_files
        if (ep := AutomationService.extract_episode_tag(sub_file.name, fallback_season=fallback_season))
    }
    return sorted(tags)


def _resolve_incoming_subtitle_target(target_dir: Path, sub_files: list[Path]) -> tuple[Path, list[str]]:
    target_dir = target_dir.resolve()
    ep_tags = _incoming_subtitle_episode_tags(sub_files, target_dir)
    category = AutomationService.detect_category_from_path(target_dir)

    quality_folder = (
        target_dir.name.casefold() == "fullhd"
        or bool(re.search(r"(?i)(2160p|4k|uhd|1080p|fullhd|fhd|720p|480p|360p|240p)", target_dir.name))
        or target_dir.name.casefold().endswith(("-softsub", "-hardsub"))
    )
    if quality_folder and (
        category == "Movies"
        or (
            category in ("Series", "Anime")
            and AutomationService.SEASON_DIR_REGEX.match(target_dir.parent.name)
        )
    ):
        target_dir = target_dir.parent

    if category in ("Series", "Anime"):
        if ep_tags and not AutomationService.SEASON_DIR_REGEX.match(target_dir.name):
            target_dir = target_dir / f"S{int(ep_tags[0][1:3]):02d}"
        elif not AutomationService.SEASON_DIR_REGEX.match(target_dir.name):
            try:
                local_seasons = [
                    child for child in target_dir.iterdir()
                    if child.is_dir() and AutomationService.SEASON_DIR_REGEX.match(child.name)
                ]
            except OSError:
                local_seasons = []
            if len(local_seasons) == 1:
                target_dir = local_seasons[0]

    # بار دوم پس از مشخص شدن پوشه فصل، دوباره تگ قسمت را با fallback_season استخراج کن
    # (تا اگر نام زیرنویس فقط E01 بود، الان به SxxE01 تبدیل شود)
    ep_tags = _incoming_subtitle_episode_tags(sub_files, target_dir)
    return target_dir.resolve(), ep_tags




def _incoming_manual_options_kb(token: str):
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text="🔎 جستجوی دوباره با نام دلخواه",
        callback_data=f"subfind:search:{token}",
    ))
    kb.row(InlineKeyboardButton(
        text="🔗 ارسال لینک یا مسیر پوشه سرور",
        callback_data=f"subfind:folder:{token}",
    ))
    kb.row(InlineKeyboardButton(
        text="📂 انتخاب دستی مقصد از Workspace",
        callback_data=f"subfind:manual:{token}",
    ))
    kb.row(InlineKeyboardButton(text="❌ لغو", callback_data=f"subfind:cancel:{token}"))
    return kb.as_markup()


def _local_target_from_remote_folder(remote_path: str) -> tuple[Path, str]:
    parts = [part for part in str(remote_path or "").replace("\\", "/").split("/") if part]
    lowered = [part.casefold() for part in parts]
    try:
        english_index = lowered.index("english")
    except ValueError as exc:
        raise ValueError("مسیر انتخاب‌شده داخل ریشه /English نیست.") from exc
    if english_index + 2 >= len(parts):
        raise ValueError("لینک باید به پوشهٔ یک فیلم یا عنوان سریال اشاره کند.")

    category_key = lowered[english_index + 1]
    categories = {"movies": "Movies", "series": "Series", "anime": "Anime"}
    category = categories.get(category_key)
    if not category:
        raise ValueError("فقط پوشه‌های Movies، Series و Anime پشتیبانی می‌شوند.")

    title_parts = parts[english_index + 2:]
    if not title_parts:
        raise ValueError("نام پوشهٔ فیلم یا سریال در لینک مشخص نیست.")
    workspace = Path(cfg.get("paths", "workspace_dir", "./workspace")).resolve()
    return (workspace / category / Path(*title_parts)).resolve(), category


def _incoming_episode_tags_with_fallback(
    info: dict,
    sub_files: list[Path],
    target_dir: Path,
    explicit_episode: str = "",
) -> list[str]:
    tags = _incoming_subtitle_episode_tags(sub_files, target_dir)
    if tags:
        return tags

    reference = str(explicit_episode or info.get("reference") or "")
    tag = AutomationService.extract_episode_tag(reference)
    if tag:
        return [tag]
    return []


async def _prepare_incoming_subtitle_media(
    call: CallbackQuery, target_dir: Path, subs: list[Path], episode_tags: list[str],
) -> bool:
    media_category = AutomationService.detect_category_from_path(target_dir)
    if media_category not in ("Series", "Anime", "Movies"):
        return False
    if media_category in ("Series", "Anime") and not episode_tags:
        if target_dir.exists():
            return False
        manual_token = uuid.uuid4().hex[:8]
        PENDING_INCOMING_SUBTITLES[manual_token] = {
            "sub_files": [str(path.resolve()) for path in subs],
            "candidates": [],
        }
        await call.message.edit_text(
            "⚠️ پوشه انتخاب‌شده فقط روی سرور وجود دارد، اما از نام زیرنویس تگ قسمت معتبری مثل "
            "<code>S01E03</code> تشخیص داده نشد. برای جلوگیری از دانلود اشتباه کل فصل، "
            "هیچ فایلی دریافت نشد. مقصد را دستی انتخاب کنید یا نام فایل زیرنویس را اصلاح کنید.",
            reply_markup=_incoming_manual_options_kb(manual_token),
            parse_mode="HTML",
        )
        await call.answer()
        return True

    remote_path = AutomationService.compute_server_remote_dir_for_local_path(target_dir)
    try:
        remote_results = await CuteFTPService.inspect_remote_dir_all(remote_path)
    except Exception as exc:
        logging.exception("Could not inspect remote subtitle destination %s", remote_path)
        await call.message.edit_text(
            f"❌ بررسی پوشه روی سرور ناموفق بود: <code>{html.escape(str(exc)[:400])}</code>",
            parse_mode="HTML",
        )
        await call.answer()
        return True

    existing_servers = [item for item in remote_results if item.get("exists")]
    if not existing_servers and target_dir.exists():
        return False
    if not existing_servers:
        errors = [
            str(item.get("error") or "")
            for item in remote_results
            if item.get("error")
        ]
        detail = f"\nجزئیات: <code>{html.escape(errors[0][:250])}</code>" if errors else ""
        manual_token = uuid.uuid4().hex[:8]
        PENDING_INCOMING_SUBTITLES[manual_token] = {
            "sub_files": [str(path.resolve()) for path in subs],
            "candidates": [],
        }
        await call.message.edit_text(
            "⚠️ پوشه مقصد در هیچ‌یک از سرورهای قابل بررسی پیدا نشد؛ دانلود متوقف شد."
            + detail
            + "\nمی‌توانید مقصد را به‌صورت دستی از Workspace انتخاب کنید.",
            reply_markup=_incoming_manual_options_kb(manual_token),
            parse_mode="HTML",
        )
        await call.answer()
        return True

    if len(existing_servers) > 1:
        server_token = uuid.uuid4().hex[:8]
        PENDING_REMOTE_SUBTITLE_DOWNLOADS[server_token] = {
            "target_dir": str(target_dir),
            "sub_files": [str(path.resolve()) for path in subs],
            "episode_tags": episode_tags,
            "media_category": media_category,
            "remote_path": remote_path,
            "servers": [
                {
                    "server_id": str(item.get("server_id") or ""),
                    "server_name": str(item.get("server_name") or item.get("server_id") or "سرور"),
                    "public_url": str(item.get("public_url") or ""),
                    "remote_dir": str(item.get("remote_dir") or remote_path),
                }
                for item in existing_servers
                if item.get("server_id")
            ],
        }
        kb = InlineKeyboardBuilder()
        for item in PENDING_REMOTE_SUBTITLE_DOWNLOADS[server_token]["servers"]:
            label = f"☁️ {item['server_name']}"
            if item.get("public_url"):
                label += " · دارای ایندکس"
            kb.row(
                InlineKeyboardButton(
                    text=label[:60],
                    callback_data=f"subfind:remote:{server_token}:{item['server_id']}",
                )
            )
        kb.row(
            InlineKeyboardButton(
                text="❌ لغو",
                callback_data=f"subfind:cancel_remote:{server_token}",
            )
        )
        media_label = (
            f"🎬 فیلم: <code>{html.escape(target_dir.name)}</code>"
            if media_category == "Movies"
            else f"🎞 قسمت‌ها: <code>{html.escape(', '.join(episode_tags))}</code>"
        )
        await call.message.edit_text(
            "📂 این پوشه روی بیش از یک سرور پیدا شد. برای جلوگیری از دریافت نسخه اشتباه، "
            "سرور منبع را انتخاب کنید:\n\n"
            f"{media_label}\n"
            f"📁 مقصد محلی: <code>{html.escape(str(target_dir))}</code>",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await call.answer("سرور منبع را انتخاب کنید.")
        return True

    await _start_remote_subtitle_media_sync(
        call,
        target_dir,
        subs,
        episode_tags,
        remote_path,
        existing_servers[0],
        media_category,
    )

    return True


async def _show_incoming_subtitle_actions(
        call_or_msg: CallbackQuery | Message,
        target_dir: Path,
        sub_files: list[Path],
        selected_eps: list[str] | None = None,
        server_id: str | None = None,
):
    target_dir, inferred_eps = _resolve_incoming_subtitle_target(target_dir, sub_files)
    ep_tags = sorted(set(selected_eps or inferred_eps))
    if server_id is None and isinstance(call_or_msg, CallbackQuery):
        if await _prepare_incoming_subtitle_media(call_or_msg, target_dir, sub_files, ep_tags):
            return
    token = uuid.uuid4().hex[:8]
    PENDING_INCOMING_SUBTITLES[token] = {
        "target_dir": str(target_dir.resolve()),
        "sub_files": [str(p.resolve()) for p in sub_files if p.exists()],
        "episode_tags": ep_tags,
        "server_id": str(server_id) if server_id else None,
    }

    category = AutomationService.detect_category_from_path(target_dir)
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="🚀 شروع فوری اتوماسیون با این زیرنویس",
            callback_data=f"subfind:auto:{token}",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="📂 باز کردن این پوشه در پنل اتوماسیون",
            callback_data=f"subfind:open_dir:{token}",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="☁️ فقط آپلود زیرنویس در پوشه مقصد",
            callback_data=f"subfind:upload:{token}",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="🔍 انتخاب پوشه دیگر از لیست Workspace",
            callback_data=f"subfind:manual:{token}",
        )
    )
    kb.row(InlineKeyboardButton(text="❌ لغو", callback_data=f"subfind:cancel:{token}"))

    text = (
        "✅ <b>پوشه مقصد زیرنویس مشخص شد</b>\n"
        f"🎬 عنوان/پوشه: <b>{html.escape(target_dir.parent.name if AutomationService.SEASON_DIR_REGEX.match(target_dir.name) else target_dir.name)}</b>\n"
        f"📁 دسته‌بندی: <b>{html.escape(category)}</b>\n"
        f"📂 مسیر فصل/فیلم: <code>{html.escape(str(target_dir))}</code>\n"
        f"🎞 قسمت‌های شناسایی‌شده: <code>{html.escape(', '.join(ep_tags) or 'همه قسمت‌های موجود در پوشه')}</code>\n"
        f"📄 تعداد زیرنویس‌ها: <b>{len(sub_files)}</b>\n\n"
        "می‌توانید بلافاصله اتوماسیون را شروع کنید یا پوشه را باز کنید:"
    )

    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(
            text,
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    else:
        await call_or_msg.answer(
            text,
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


def _copy_incoming_subs_into_target_srt_folder(target_dir: Path, sub_files: list[Path]) -> list[Path]:
    """کپی کردن فوری زیرنویس‌های دریافتی به داخل پوشه استاندارد srt مقصد تا در مرورگر پوشه آماده باشند."""
    category = AutomationService.detect_category_from_path(target_dir)
    is_series = AutomationService.is_series_season_dir(target_dir) or category in ("Series", "Anime")

    if is_series:
        srt_fa_dir = (target_dir / "srt") if category == "Anime" else (target_dir / "srt" / "FA")
        srt_en_dir = (target_dir / "srt") if category == "Anime" else (target_dir / "srt" / "EN")
    else:
        srt_fa_dir = target_dir / "srt"
        srt_en_dir = target_dir / "srt"

    srt_fa_dir.mkdir(parents=True, exist_ok=True)
    srt_en_dir.mkdir(parents=True, exist_ok=True)

    copied: list[Path] = []
    for src in sub_files:
        if not src.exists() or src.suffix.lower() not in SubtitleService.SUB_EXTENSIONS:
            continue
        low = src.name.casefold()
        is_en = low.startswith("en_") or ".en." in low or low.endswith(("_en.srt", "_en.ass", "_en.ssa"))
        dest_folder = srt_en_dir if (is_en and category != "Anime") else srt_fa_dir
        dest_path = dest_folder / src.name
        if src.resolve() != dest_path.resolve():
            shutil.copy2(src, dest_path)
        if dest_path.suffix.lower() == ".srt":
            SubtitleService.normalize_srt_utf8(dest_path)
        copied.append(dest_path.resolve())
    return copied


@router.callback_query(F.data.startswith("subfind:auto:"))
async def cb_incoming_subtitle_auto(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    info = PENDING_INCOMING_SUBTITLES.pop(token, None)
    if not info:
        return await call.answer("این انتخاب منقضی شده است.", show_alert=True)
    await state.update_data(
        sauto_incoming_subs=[],
        sauto_server_id=info.get("server_id"),
    )

    target_dir = Path(info["target_dir"])
    subs = [Path(p) for p in info["sub_files"] if Path(p).exists()]
    target_dir, inferred_eps = _resolve_incoming_subtitle_target(target_dir, subs)
    eps = list(info.get("episode_tags") or inferred_eps)

    # اگر در نام زیرنویس تگ قسمت نبود، قسمت‌های موجود در پوشه فصل را اسکن کن
    if not eps:
        eps = AutomationService.scan_available_episodes_in_season(target_dir)
        if eps and info.get("server_id") is None:
            if await _prepare_incoming_subtitle_media(call, target_dir, subs, eps):
                return

    plans = await AutomationService.analyze_multi_episodes_plan(target_dir, eps)
    if not plans:
        # اگر 아직 ویدئویی در پوشه نیست یا نیاز به بررسی دستی پوشه است، زیرنویس را در پوشه بگذار و پوشه را باز کن!
        _copy_incoming_subs_into_target_srt_folder(target_dir, subs)
        await call.answer("📂 زیرنویس در پوشه قرار گرفت؛ پوشه باز شد.", show_alert=False)
        return await _render_smart_auto_browser(call, state, target_dir, page=0)

    await _init_smart_auto_batch(call, state, target_dir, eps, pre_uploaded_subs=subs)


@router.callback_query(F.data.startswith("subfind:open_dir:"))
async def cb_incoming_subtitle_open_dir(call: CallbackQuery, state: FSMContext):
    """قرار دادن زیرنویس در پوشه انتخاب‌شده و باز کردن مستقیم همان پوشه در پنل اتوماسیون"""
    token = call.data.split(":")[2]
    info = PENDING_INCOMING_SUBTITLES.pop(token, None)
    if not info:
        return await call.answer("این انتخاب منقضی شده است.", show_alert=True)

    target_dir = Path(info["target_dir"])
    subs = [Path(p) for p in info["sub_files"] if Path(p).exists()]
    target_dir, eps = _resolve_incoming_subtitle_target(target_dir, subs)

    # ساخت ساختار فصل/فیلم و کپی زیرنویس در پوشه srt همان مقصد
    category = AutomationService.detect_category_from_path(target_dir)
    if category in ("Series", "Anime") or AutomationService.SEASON_DIR_REGEX.match(target_dir.name):
        await AutomationService.create_season_structure_from_server(target_dir, category=category)
    else:
        AutomationService.create_movie_structure(target_dir)

    placed_subs = _copy_incoming_subs_into_target_srt_folder(target_dir, subs)
    await state.update_data(
        sauto_incoming_subs=[str(p) for p in placed_subs],
        sauto_selected_eps=eps,
        sauto_server_id=info.get("server_id"),
    )
    await call.answer("📂 پوشه باز شد و زیرنویس در پوشه srt قرار گرفت!")
    await _render_smart_auto_browser(call, state, target_dir, page=0)


@router.callback_query(F.data.startswith("subfind:upload:"))
async def cb_incoming_subtitle_upload(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    info = PENDING_INCOMING_SUBTITLES.pop(token, None)
    if not info:
        return await call.answer("این انتخاب منقضی شده است.", show_alert=True)
    await state.update_data(
        sauto_incoming_subs=[],
        sauto_server_id=info.get("server_id"),
    )
    await _start_incoming_subtitle_upload_batch(
        call,
        Path(info["target_dir"]),
        [Path(p) for p in info["sub_files"]],
        server_id=info.get("server_id"),
    )


@router.callback_query(F.data.startswith("subfind:manual:"))
async def cb_incoming_subtitle_manual(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    info = PENDING_INCOMING_SUBTITLES.pop(token, None)
    if not info:
        return await call.answer("این انتخاب منقضی شده است.", show_alert=True)
    subs = [Path(p) for p in info["sub_files"]]
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await state.update_data(
        sauto_incoming_subs=[str(p.resolve()) for p in subs],
        sauto_server_id=None,
    )
    await _render_smart_auto_browser(call, state, workspace, page=0)


@router.callback_query(F.data.startswith("subfind:cancel:"))
async def cb_incoming_subtitle_cancel(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    PENDING_INCOMING_SUBTITLES.pop(token, None)
    await state.update_data(
        sauto_incoming_subs=[],
        sauto_server_id=None,
        sauto_fullhd_source_map={},
    )
    await call.message.edit_text("⏭ عملیات زیرنویس لغو شد.", reply_markup=main_menu_kb())


@incoming_subtitle_router.message(F.document)
async def catch_direct_subtitle_drop_for_smart_auto(message: Message, state: FSMContext):
    """
    دریافت مستقیم فایل زیرنویس در هر وضعیتی (حتی زمانی که قبلاً داخل منوی فایل‌منیجر، دانلود یا اتوماسیون بوده‌اید).
    فقط اگر ربات در یکی از مراحل صریحِ درخواست آپلود زیرنویس باشد، به این هندلر وارد نمی‌شود.
    """
    if not is_admin(message.from_user.id):
        return

    current_state = await state.get_state()
    if current_state in _EXPLICIT_SUB_UPLOAD_STATES:
        return

    fname = safe_basename(message.document.file_name)
    ext_low = Path(fname).suffix.lower()
    if ext_low not in (".srt", ".ass", ".ssa", ".zip", ".rar", ".7z"):
        logging.info(
            "Incoming document ignored by subtitle matcher: user_id=%s file_name=%r mime_type=%r",
            message.from_user.id if message.from_user else None,
            fname,
            message.document.mime_type,
        )
        return

    logging.info(
        "Incoming subtitle received for destination matching: user_id=%s file_name=%r state=direct",
        message.from_user.id,
        fname,
    )

    wait_msg = await message.answer(
        f"🔎 در حال بررسی فایل <code>{html.escape(fname)}</code> و جستجوی پوشه‌های مرتبط در Workspace و سرور...",
        parse_mode="HTML"
    )

    temp_dir = cfg.data_dir / "_incoming_subs" / uuid.uuid4().hex[:8]
    temp_dir.mkdir(parents=True, exist_ok=True)
    saved_p = temp_dir / fname
    try:
        await message.bot.download(message.document, destination=saved_p)
    except Exception as exc:
        logging.exception("Could not download incoming subtitle document %s", fname)
        return await wait_msg.edit_text(
            f"❌ دریافت فایل از تلگرام ناموفق بود: <code>{html.escape(str(exc)[:500])}</code>",
            parse_mode="HTML",
        )

    sub_files: list[Path] = []
    if ext_low in SubtitleService.ARCHIVE_EXTENSIONS:
        try:
            extracted = SubtitleService.extract_archive(saved_p, temp_dir, remove_archive=True)
            sub_files = [p for p in extracted if p.suffix.lower() in SubtitleService.SUB_EXTENSIONS]
        except Exception as exc:
            return await wait_msg.edit_text(f"❌ خطا در اکسترکت فایل فشرده:\n<code>{html.escape(str(exc))}</code>", parse_mode="HTML")
        if not sub_files:
            return await wait_msg.edit_text("❌ فایل فشرده اکسترکت شد اما زیرنویسی داخل آن نبود.")
    else:
        if ext_low == ".srt":
            SubtitleService.normalize_srt_utf8(saved_p)
        sub_files = [saved_p]

    search_references = [fname] + [p.name for p in sub_files[:5]]
    candidates = []
    search_errors = []
    for reference in search_references:
        try:
            candidates = await AutomationService.search_media_destination_candidates(reference, limit=7)
        except Exception as exc:
            logging.warning("Subtitle destination search failed for %s: %s", reference, exc)
            search_errors.append(str(exc))
        if candidates:
            break

    # اگر از طریق متد جدید کاندیدایی پیدا نشد، از متد لوکال قدیمی هم به عنوان پشتیبان کمک بگیر
    if not candidates:
        for reference in search_references:
            fallback_dir, fallback_eps = AutomationService.find_matching_workspace_folder_for_sub(reference)
            if fallback_dir and fallback_dir.exists():
                cat = AutomationService.detect_category_from_path(fallback_dir)
                candidates.append({
                    "name": fallback_dir.name,
                    "label": f"{fallback_dir.parent.name} · {fallback_dir.name}" if AutomationService.SEASON_DIR_REGEX.match(fallback_dir.name) else fallback_dir.name,
                    "category": cat,
                    "path": str(fallback_dir.resolve()),
                    "remote_path": AutomationService.compute_server_remote_dir_for_local_path(fallback_dir),
                    "score": 1.0,
                    "exists_local": True,
                    "episode_tag": fallback_eps[0] if fallback_eps else "",
                })
                break

    if candidates:
        token = uuid.uuid4().hex[:8]
        PENDING_INCOMING_SUBTITLES[token] = {
            "sub_files": [str(p.resolve()) for p in sub_files],
            "candidates": candidates,
            "reference": fname,
        }
        kb = InlineKeyboardBuilder()
        lines = []
        for idx, candidate in enumerate(candidates):
            loc_icon = "📂" if candidate.get("exists_local") else "☁️"
            kb.row(
                InlineKeyboardButton(
                    text=f"{loc_icon} {candidate['label'][:42]}",
                    callback_data=f"subfind:pick:{token}:{idx}",
                )
            )
            lines.append(
                f"<b>{idx + 1}.</b> {html.escape(candidate['label'])} "
                f"— <code>{html.escape(candidate['category'])}</code> "
                f"({'موجود در Workspace' if candidate.get('exists_local') else 'موجود در سرور'})"
            )
        kb.row(InlineKeyboardButton(text="🔎 پیشنهادها مناسب نیست؛ جستجوی دستی عنوان", callback_data=f"subfind:search:{token}"))
        kb.row(InlineKeyboardButton(text="🔗 ارسال لینک یا مسیر پوشه سرور", callback_data=f"subfind:folder:{token}"))
        kb.row(
            InlineKeyboardButton(
                text="📂 انتخاب دستی مقصد از Workspace",
                callback_data=f"subfind:manual:{token}",
            )
        )
        kb.row(InlineKeyboardButton(text="❌ لغو", callback_data=f"subfind:cancel:{token}"))
        query = AutomationService.extract_media_title_query(fname)
        if not query and sub_files:
            query = AutomationService.extract_media_title_query(sub_files[0].name)
        return await wait_msg.edit_text(
            f"🔎 عنوان تشخیص‌داده‌شده از زیرنویس: <b>{html.escape(query or 'نامشخص')}</b>\n"
            f"📄 تعداد فایل‌های زیرنویس: <b>{len(sub_files)}</b>\n\n"
            "چند مقصد احتمالی از روی نام زیرنویس و پوشه‌های Workspace/سرور پیدا شد. "
            "پوشه مورد نظر را انتخاب کنید:\n\n"
            + "\n".join(lines),
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    token = uuid.uuid4().hex[:8]
    PENDING_INCOMING_SUBTITLES[token] = {
        "sub_files": [str(p.resolve()) for p in sub_files],
        "candidates": [],
        "reference": fname,
    }
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔎 جستجوی دستی نام فیلم/سریال", callback_data=f"subfind:search:{token}"))
    kb.row(InlineKeyboardButton(text="🔗 ارسال لینک یا مسیر پوشه سرور", callback_data=f"subfind:folder:{token}"))
    kb.row(
        InlineKeyboardButton(
            text="📂 انتخاب دستی مقصد از Workspace",
            callback_data=f"subfind:manual:{token}",
        )
    )
    kb.row(InlineKeyboardButton(text="❌ لغو", callback_data=f"subfind:cancel:{token}"))
    error_note = (
        f"\nجزئیات بررسی: <code>{html.escape(search_errors[-1][:200])}</code>"
        if search_errors else ""
    )
    await wait_msg.edit_text(
        f"📥 تعداد <b>{len(sub_files)}</b> فایل زیرنویس دریافت شد، اما مقصد مطمئنی از روی نام پیدا نشد."
        f"{error_note}\n"
        "می‌توانید پوشه فیلم یا فصل سریال را دستی انتخاب کنید:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )



@router.callback_query(F.data.startswith("subfind:search:"))
async def cb_incoming_subtitle_manual_search(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    if token not in PENDING_INCOMING_SUBTITLES:
        return await call.answer("این درخواست منقضی شده است؛ دوباره زیرنویس را ارسال کنید.", show_alert=True)
    await state.update_data(incoming_subtitle_token=token)
    await state.set_state(SubtitleStates.waiting_incoming_subtitle_search)
    await call.message.edit_text(
        "🔎 <b>جستجوی دستی مقصد</b>\n"
        "نام فیلم یا سریال را وارد کنید. برای سریال می‌توانید شماره قسمت را هم بنویسید؛ "
        "مثلاً <code>Miraculous S07E05</code>.\n\n"
        "نام اصلی زیرنویس نیز برای تشخیص قسمت حفظ می‌شود.",
        parse_mode="HTML",
    )
    await call.answer()


@router.message(SubtitleStates.waiting_incoming_subtitle_search)
async def handle_incoming_subtitle_manual_search(message: Message, state: FSMContext):
    query = str(message.text or "").strip()
    if len(query) < 2:
        return await message.answer("⚠️ لطفاً نام فیلم یا سریال را وارد کنید.")

    data = await state.get_data()
    token = str(data.get("incoming_subtitle_token") or "")
    info = PENDING_INCOMING_SUBTITLES.get(token)
    if not info:
        await state.clear()
        return await message.answer("این درخواست منقضی شده است؛ لطفاً زیرنویس را دوباره ارسال کنید.")

    original_tag = AutomationService.extract_episode_tag(str(info.get("reference") or ""))
    search_reference = query
    if original_tag and not AutomationService.extract_episode_tag(query):
        search_reference = f"{query} {original_tag}"

    candidates = []
    try:
        candidates = await AutomationService.search_media_destination_candidates(search_reference, limit=8)
    except Exception as exc:
        logging.exception("Manual subtitle destination search failed for %s", query)

    if not candidates:
        try:
            local_dir, local_eps = AutomationService.find_matching_workspace_folder_for_sub(search_reference)
            if local_dir and local_dir.exists():
                category = AutomationService.detect_category_from_path(local_dir)
                candidates = [{
                    "name": local_dir.name,
                    "label": (
                        f"{local_dir.parent.name} · {local_dir.name}"
                        if AutomationService.SEASON_DIR_REGEX.match(local_dir.name)
                        else local_dir.name
                    ),
                    "category": category,
                    "path": str(local_dir.resolve()),
                    "remote_path": AutomationService.compute_server_remote_dir_for_local_path(local_dir),
                    "score": 1.0,
                    "exists_local": True,
                    "episode_tag": (local_eps or [original_tag or ""])[0],
                }]
        except Exception:
            logging.exception("Manual local subtitle destination fallback failed for %s", query)

    await state.clear()
    if not candidates:
        return await message.answer(
            f"❌ برای عبارت <b>{html.escape(query)}</b> مقصد مناسبی پیدا نشد.\n"
            "می‌توانید عبارت دیگری جستجو کنید، لینک/مسیر پوشه را بفرستید یا مقصد را از Workspace انتخاب کنید:",
            reply_markup=_incoming_manual_options_kb(token),
            parse_mode="HTML",
        )

    info["candidates"] = candidates
    info["reference"] = search_reference
    kb = InlineKeyboardBuilder()
    lines = []
    for idx, candidate in enumerate(candidates):
        loc_icon = "📂" if candidate.get("exists_local") else "☁️"
        kb.row(InlineKeyboardButton(
            text=f"{loc_icon} {str(candidate.get('label') or candidate.get('name') or 'مقصد')[:42]}",
            callback_data=f"subfind:pick:{token}:{idx}",
        ))
        lines.append(
            f"<b>{idx + 1}.</b> {html.escape(str(candidate.get('label') or candidate.get('name') or 'مقصد'))} "
            f"— <code>{html.escape(str(candidate.get('category') or ''))}</code> "
            f"({'موجود در Workspace' if candidate.get('exists_local') else 'موجود در سرور'})"
        )
    kb.row(InlineKeyboardButton(text="🔎 جستجوی عبارت دیگر", callback_data=f"subfind:search:{token}"))
    kb.row(InlineKeyboardButton(text="🔗 ارسال لینک یا مسیر پوشه سرور", callback_data=f"subfind:folder:{token}"))
    kb.row(InlineKeyboardButton(text="📂 انتخاب دستی از Workspace", callback_data=f"subfind:manual:{token}"))
    kb.row(InlineKeyboardButton(text="❌ لغو", callback_data=f"subfind:cancel:{token}"))
    await message.answer(
        f"🔎 نتایج جستجوی دستی برای <b>{html.escape(query)}</b>:\n\n"
        + "\n".join(lines)
        + "\n\nپوشه درست را انتخاب کنید:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("subfind:folder:"))
async def cb_incoming_subtitle_folder_reference(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    if token not in PENDING_INCOMING_SUBTITLES:
        return await call.answer("این درخواست منقضی شده است؛ دوباره زیرنویس را ارسال کنید.", show_alert=True)
    await state.update_data(incoming_subtitle_token=token)
    await state.set_state(SubtitleStates.waiting_incoming_subtitle_folder_reference)
    await call.message.edit_text(
        "🔗 <b>لینک یا مسیر پوشهٔ سرور را ارسال کنید</b>\n"
        "لینک عمومی HTTP(S)، لینک FTP(S) یا مسیر مطلق FTP قابل قبول است.\n\n"
        "نمونه مسیر:\n<code>/English/Series/Show.Name/S07</code>\n\n"
        "اگر نام زیرنویس شماره قسمت را ندارد، بعد از لینک بنویسید:\n"
        "<code>https://example.com/English/Series/Show.Name/S07/ | S07E05</code>",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await call.answer()


@router.message(SubtitleStates.waiting_incoming_subtitle_folder_reference)
async def handle_incoming_subtitle_folder_reference(message: Message, state: FSMContext):
    raw = str(message.text or "").strip()
    if not raw:
        return await message.answer("⚠️ لینک یا مسیر پوشه را ارسال کنید.")

    if "|" in raw:
        folder_reference, explicit_episode_text = [part.strip() for part in raw.split("|", 1)]
    else:
        folder_reference, explicit_episode_text = raw, ""

    data = await state.get_data()
    token = str(data.get("incoming_subtitle_token") or "")
    info = PENDING_INCOMING_SUBTITLES.get(token)
    if not info:
        await state.clear()
        return await message.answer("این درخواست منقضی شده است؛ لطفاً زیرنویس را دوباره ارسال کنید.")

    try:
        matches = await CuteFTPService.inspect_remote_folder_reference(folder_reference)
    except Exception as exc:
        logging.warning("Could not resolve incoming subtitle folder reference %r: %s", folder_reference, exc)
        return await message.answer(
            f"❌ لینک/مسیر پوشه قابل تبدیل به مسیر سرور نیست:\n<code>{html.escape(str(exc)[:700])}</code>\n\n"
            "لطفاً لینک پوشهٔ اصلی را بفرستید یا مسیر FTP را با /English/... وارد کنید.",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    if not matches:
        return await message.answer(
            "❌ پوشه در سرورهای منطبق پیدا نشد یا دسترسی FTP به آن برقرار نیست.\n"
            "لینک دیگری بفرستید یا از جستجوی دستی استفاده کنید:",
            reply_markup=_incoming_manual_options_kb(token),
            parse_mode="HTML",
        )

    sub_files = [Path(path) for path in info.get("sub_files", []) if Path(path).exists()]
    first_path = str(matches[0].get("remote_dir") or "")
    try:
        target_dir, media_category = _local_target_from_remote_folder(first_path)
        # Keep the exact remote-relative directory (including FullHD/1080p)
        # during transfer; _show_incoming_subtitle_actions normalizes it later.
        inferred_tags = _incoming_episode_tags_with_fallback(
            info,
            sub_files,
            target_dir,
            explicit_episode_text,
        )
    except Exception as exc:
        return await message.answer(
            f"❌ مسیر مقصد نامعتبر است: <code>{html.escape(str(exc)[:500])}</code>",
            parse_mode="HTML",
        )

    episode_tags = list(inferred_tags)

    if media_category in ("Series", "Anime") and not episode_tags:
        return await message.answer(
            "⚠️ پوشه پیدا شد، اما شماره قسمت مشخص نیست؛ برای جلوگیری از دانلود کل فصل، قسمت را هم ارسال کنید.\n"
            "فرمت: <code>لینک پوشه | S07E05</code>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    server_choices = [
        {
            "server_id": str(item.get("server_id") or ""),
            "server_name": str(item.get("server_name") or item.get("server_id") or "سرور"),
            "public_url": str(item.get("public_url") or ""),
            "remote_dir": str(item.get("remote_dir") or first_path),
        }
        for item in matches
        if item.get("server_id")
    ]
    if not server_choices:
        return await message.answer("❌ سرور منبع معتبر برای این پوشه پیدا نشد.")

    PENDING_INCOMING_SUBTITLES.pop(token, None)
    await state.clear()

    if len(server_choices) > 1:
        remote_token = uuid.uuid4().hex[:8]
        PENDING_REMOTE_SUBTITLE_DOWNLOADS[remote_token] = {
            "target_dir": str(target_dir),
            "sub_files": [str(path.resolve()) for path in sub_files],
            "episode_tags": episode_tags,
            "media_category": media_category,
            "remote_path": str(server_choices[0]["remote_dir"]),
            "servers": server_choices,
        }
        kb = InlineKeyboardBuilder()
        for item in server_choices:
            label = f"☁️ {item['server_name']}"
            if item.get("public_url"):
                label += " · دارای ایندکس"
            kb.row(InlineKeyboardButton(
                text=label[:60],
                callback_data=f"subfind:remote:{remote_token}:{item['server_id']}",
            ))
        kb.row(InlineKeyboardButton(
            text="❌ لغو",
            callback_data=f"subfind:cancel_remote:{remote_token}",
        ))
        await message.answer(
            "📂 این پوشه روی چند سرور پیدا شد؛ سرور منبع را انتخاب کنید:\n"
            f"📁 مسیر محلی: <code>{html.escape(str(target_dir))}</code>\n"
            f"🎞 قسمت‌ها: <code>{html.escape(', '.join(episode_tags) or 'همه فایل‌های فیلم')}</code>",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    await _start_remote_subtitle_media_sync(
        message,
        target_dir,
        sub_files,
        episode_tags,
        str(server_choices[0]["remote_dir"]),
        server_choices[0],
        media_category,
    )


@router.callback_query(F.data.startswith("subfind:pick:"))
async def cb_incoming_subtitle_pick(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    if len(parts) != 4:
        return await call.answer("درخواست نامعتبر است.", show_alert=True)
    token, idx_text = parts[2], parts[3]
    info = PENDING_INCOMING_SUBTITLES.pop(token, None)
    if not info:
        return await call.answer("این پیشنهاد منقضی شده است.", show_alert=True)
    try:
        candidate = info.get("candidates", [])[int(idx_text)]
    except (IndexError, ValueError, TypeError):
        return await call.answer("پوشهٔ انتخاب‌شده معتبر نیست.", show_alert=True)

    subs = [Path(p) for p in info["sub_files"] if Path(p).exists()]
    target_dir, episode_tags = _resolve_incoming_subtitle_target(
        Path(candidate["path"]),
        subs,
    )
    # Some archives carry the episode tag in the archive filename while the
    # extracted subtitle filenames inside are generic (for example, subtitle.srt).
    candidate_tag = str(candidate.get("episode_tag") or "").strip().upper()
    candidate_match = re.fullmatch(r"S(\d{1,2})E(\d{1,3})", candidate_tag)
    if not episode_tags and candidate_match:
        candidate_tag = (
            f"S{int(candidate_match.group(1)):02d}E{int(candidate_match.group(2)):02d}"
        )
        episode_tags = [candidate_tag]
        if (
            candidate.get("category") in ("Series", "Anime")
            and not AutomationService.SEASON_DIR_REGEX.match(target_dir.name)
        ):
            target_dir = target_dir / f"S{int(candidate_match.group(1)):02d}"

    await _show_incoming_subtitle_actions(
        call,
        target_dir,
        subs,
        episode_tags,
    )


@router.callback_query(F.data.startswith("subfind:remote:"))
async def cb_incoming_subtitle_remote_server(call: CallbackQuery):
    parts = call.data.split(":", 3)
    if len(parts) != 4:
        return await call.answer("درخواست انتخاب سرور معتبر نیست.", show_alert=True)
    token, server_id = parts[2], parts[3]
    info = PENDING_REMOTE_SUBTITLE_DOWNLOADS.pop(token, None)
    if not info:
        return await call.answer("این انتخاب منقضی شده است؛ دوباره زیرنویس را ارسال کنید.", show_alert=True)

    server = next(
        (item for item in info.get("servers", []) if item.get("server_id") == server_id),
        None,
    )
    if not server:
        return await call.answer("سرور انتخاب‌شده در فهرست این درخواست نیست.", show_alert=True)

    await _start_remote_subtitle_media_sync(
        call,
        Path(info["target_dir"]),
        [Path(p) for p in info.get("sub_files", []) if Path(p).exists()],
        list(info.get("episode_tags", [])),
        str(server.get("remote_dir") or info["remote_path"]),
        server,
        str(info.get("media_category") or "Series"),
    )


@router.callback_query(F.data.startswith("subfind:cancel_remote:"))
async def cb_incoming_subtitle_remote_cancel(call: CallbackQuery):
    token = call.data.split(":")[2]
    PENDING_REMOTE_SUBTITLE_DOWNLOADS.pop(token, None)
    await call.message.edit_text("⏭ دریافت فایل‌های سرور لغو شد.")
    await call.answer()


async def _watch_remote_subtitle_media_sync(
    status_message: Message,
    task,
    target_dir: Path,
    sub_files: list[Path],
    episode_tags: list[str],
    server_name: str,
    media_category: str = "Series",
    server_id: str | None = None,
):
    is_movie = media_category == "Movies"
    title_line = (
        f"🎬 فیلم: <code>{html.escape(target_dir.name)}</code>"
        if is_movie
        else f"🎞 قسمت‌ها: <code>{html.escape(', '.join(episode_tags))}</code>"
    )
    while not task.is_finished:
        if task.started_ts:
            progress = html.escape(str(task.progress or task.status))
        else:
            progress = "در صف دانلود FTP، منتظر نوبت"
        filename = html.escape(getattr(task, "download_name", "")[:160])
        file_line = f"📄 فایل: <code>{filename}</code>\n" if filename else ""
        status_text = (
            "📥 <b>در حال دریافت فایل‌های رسانه از سرور</b>\n"
            f"{title_line}\n"
            f"☁️ سرور: <b>{html.escape(server_name)}</b>\n"
            f"{file_line}"
            f"⚙️ وضعیت: {progress}"
        )
        await safe_throttled_edit_text(
            status_message,
            status_text,
            min_interval_sec=8.0,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await asyncio.sleep(3)

    if task.is_cancelled or "لغو" in str(task.status):
        await status_message.edit_text(
            "🛑 <b>دریافت فایل‌ها از سرور لغو شد.</b>\n"
            "هیچ مرحله‌ای از اتوماسیون شروع نشد.",
            parse_mode="HTML",
        )
        return

    if task.error:
        await status_message.edit_text(
            "❌ <b>دریافت فایل‌های رسانه از سرور ناموفق بود.</b>\n"
            f"{title_line}\n"
            f"☁️ سرور: {html.escape(server_name)}\n"
            f"⚠️ خطا: <code>{html.escape(str(task.error)[:900])}</code>\n\n"
            "زیرنویس اصلی در پوشه موقت باقی مانده است؛ می‌توانید دوباره آن را ارسال کنید "
            "یا مقصد را به‌صورت دستی انتخاب کنید.",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    result = task.result if isinstance(task.result, dict) else {}
    downloaded = int(result.get("downloaded", 0) or 0)
    skipped = int(result.get("skipped", 0) or 0)
    failed = int(result.get("failed", 0) or 0)
    total_bytes = int(result.get("bytes", 0) or 0)
    size_mb = total_bytes / (1024 * 1024)
    errors = result.get("errors", []) or []

    headline = (
        "❌ <b>دریافت بعضی فایل‌ها ناموفق بود و اتوماسیون شروع نشد.</b>"
        if failed else "✅ <b>همگام‌سازی فایل‌های رسانه انجام شد.</b>"
    )
    summary = (
        f"{headline}\n"
        f"{title_line}\n"
        f"☁️ سرور: <b>{html.escape(server_name)}</b>\n"
        f"📥 دانلود جدید: <b>{downloaded}</b>\n"
        f"⏭ فایل‌های از قبل موجود: <b>{skipped}</b>\n"
        f"❌ ناموفق: <b>{failed}</b>\n"
        f"💾 حجم دریافت‌شده: <b>{size_mb:.1f} MB</b>\n"
        f"📂 ساختار اصلی سرور در مسیر محلی حفظ شد:\n<code>{html.escape(str(target_dir))}</code>"
    )
    if errors:
        summary += "\n\n<b>موارد نیازمند بررسی:</b>\n" + "\n".join(
            f"• {html.escape(str(item)[:180])}" for item in errors[:4]
        )
    await status_message.edit_text(
        summary,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )

    if failed:
        return
    local_media = (
        bool(AutomationService._find_raw_videos_in_dir(target_dir))
        if is_movie else bool(
            set(AutomationService.scan_available_episodes_in_season(target_dir)).intersection(episode_tags)
        )
    )
    if downloaded or skipped or local_media:
        await _show_incoming_subtitle_actions(
            status_message,
            target_dir,
            sub_files,
            episode_tags,
            server_id=server_id,
        )
    else:
        await status_message.answer(
            "⚠️ فایل ویدئویی منطبق با درخواست در پوشه مقصد پیدا نشد."
        )


async def _start_remote_subtitle_media_sync(
    call: CallbackQuery | Message,
    target_dir: Path,
    sub_files: list[Path],
    episode_tags: list[str],
    remote_path: str,
    server_info: dict,
    media_category: str = "Series",
):
    is_movie = media_category == "Movies"
    if not episode_tags and not is_movie:
        warning = "تگ قسمت برای دریافت دقیق فایل‌های سریال مشخص نیست."
        if isinstance(call, CallbackQuery):
            return await call.answer(warning, show_alert=True)
        return await call.answer(warning)

    server_id = str(server_info.get("server_id") or "")
    if not server_id:
        warning = "شناسه سرور منبع معتبر نیست."
        if isinstance(call, CallbackQuery):
            return await call.answer(warning, show_alert=True)
        return await call.answer(warning)

    target_dir.mkdir(parents=True, exist_ok=True)
    if is_movie:
        task = await queue_engine.add_task(
            "ftp_download",
            f"FTP Movie Sync [{remote_path}]: {target_dir.name}",
            CuteFTPService.download_movie_files,
            remote_path,
            target_dir,
            server_id,
            notify_completion=False,
        )
    else:
        task = await queue_engine.add_task(
            "ftp_download",
            f"FTP Episode Sync [{remote_path}]: {', '.join(episode_tags)}",
            CuteFTPService.download_episode_files,
            remote_path,
            target_dir,
            episode_tags,
            server_id,
            notify_completion=False,
        )

    title_line = (
        f"🎬 فیلم: <code>{html.escape(target_dir.name)}</code>"
        if is_movie
        else f"🎞 قسمت‌ها: <code>{html.escape(', '.join(episode_tags))}</code>"
    )
    status_text = (
        "📥 <b>درخواست دریافت فایل‌ها از سرور در صف دانلود FTP قرار گرفت.</b>\n"
        f"{title_line}\n"
        f"📁 مقصد: <code>{html.escape(str(target_dir))}</code>\n"
        f"☁️ سرور: <b>{html.escape(str(server_info.get('server_name') or server_id))}</b>\n"
        f"🆔 شناسه عملیات: <code>{html.escape(task.task_id)}</code>"
    )
    if isinstance(call, CallbackQuery):
        status_message = await call.message.edit_text(
            status_text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    else:
        status_message = await call.answer(
            status_text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    monitor = asyncio.create_task(
        _watch_remote_subtitle_media_sync(
            status_message,
            task,
            target_dir,
            sub_files,
            episode_tags,
            str(server_info.get("server_name") or server_id),
            media_category,
            server_id,
        ),
        name=f"remote-subtitle-sync-{task.task_id}",
    )
    _ACTIVE_AUTOMATION_MONITORS.add(monitor)
    monitor.add_done_callback(_release_automation_monitor)
    if isinstance(call, CallbackQuery):
        await call.answer(
            "درخواست دریافت فایل‌های فیلم ثبت شد."
            if is_movie
            else "درخواست دریافت فایل‌های همین قسمت ثبت شد."
        )


async def _start_incoming_subtitle_upload_batch(
        call: CallbackQuery,
        target_dir: Path,
        sub_files: list[Path],
        server_id: str | None = None,
):
    plan = await AutomationService.analyze_and_build_plan(
        target_dir,
        AutomationService.extract_episode_tag(sub_files[0].name) if sub_files else None,
    )
    tasks = []
    skipped: list[str] = []
    batch_id = uuid.uuid4().hex[:10]

    for source in sub_files:
        if not source.exists() or source.suffix.lower() not in SubtitleService.SUB_EXTENSIONS:
            skipped.append(f"{source.name}: فایل زیرنویس معتبر موجود نیست.")
            continue

        low = source.name.casefold()
        is_english = (
                low.startswith("en_")
                or ".en." in low
                or low.endswith(("_en.srt", "_en.ass", "_en.ssa"))
        )
        if is_english and plan.category != "Anime":
            dest_dir = plan.en_sub_dest_dir
        else:
            dest_dir = plan.fa_sub_dest_dir

        dest_dir.mkdir(parents=True, exist_ok=True)
        destination = dest_dir / source.name
        if source.resolve() != destination.resolve():
            if destination.exists():
                skipped.append(f"{source.name}: فایلی با همین نام از قبل در مقصد وجود دارد؛ بازنویسی نشد.")
                continue
            shutil.copy2(source, destination)

        if destination.suffix.lower() == ".srt":
            SubtitleService.normalize_srt_utf8(destination)

        remote_dir = AutomationService.compute_server_remote_dir_for_local_path(destination)
        task = await queue_engine.add_task(
            "upload",
            f"Subtitle Upload [{remote_dir}]: {destination.name}",
            CuteFTPService.upload_path,
            destination,
            remote_dir,
            server_id=server_id,
            batch_id=batch_id,
            notify_completion=False,
        )
        tasks.append(task)

    title = plan.series_title or target_dir.name
    if not tasks:
        return await call.message.edit_text(
            "⚠️ هیچ فایل زیرنویسی برای آپلود در مقصد ثبت نشد.\n"
            + "\n".join(html.escape(item) for item in skipped[:8]),
            parse_mode="HTML",
        )

    initial = _build_automation_batch_status_text(
        title=f"آپلود زیرنویس: {title}",
        tasks=tasks,
        skipped_items=skipped,
        auto_upload=True,
    )
    status_message = await call.message.edit_text(
        initial,
        reply_markup=_automation_batch_status_markup(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    monitor = asyncio.create_task(
        _watch_smart_automation_batch(
            status_message=status_message,
            batch_id=batch_id,
            title=f"آپلود زیرنویس: {title}",
            initial_tasks=tasks,
            skipped_items=skipped,
            auto_upload=True,
            remote_root_path=AutomationService.compute_server_remote_dir_for_local_path(target_dir),
        ),
        name=f"subtitle-upload-status-{batch_id}",
    )
    _ACTIVE_AUTOMATION_MONITORS.add(monitor)
    monitor.add_done_callback(_release_automation_monitor)


# ==============================================================================
# بخش دوم: حالت دستی (همراه با صفحه‌بندی کامل پوشه‌ها و فایل‌ها)
# ==============================================================================

def _build_numbered_stem(pattern: str, orig_vid: Path, index_1based: int, total_count: int) -> str:
    if pattern == "1" or not pattern:
        return AutomationService.clean_stem_for_ebtv(orig_vid.stem)

    clean_pat = re.sub(r'[<>:"/\\|?]', "", pattern).strip()
    for ext in DownloaderService.VIDEO_EXTENSIONS:
        if clean_pat.lower().endswith(ext):
            clean_pat = clean_pat[:-len(ext)]
            break

    clean_pat = AutomationService.clean_stem_for_ebtv(clean_pat)
    num_str = f"{index_1based:02d}"
    if "*" in clean_pat:
        return clean_pat.replace("*", num_str)
    elif total_count > 1:
        return f"{clean_pat}{num_str}"
    return clean_pat


def _resolve_media_dirs(video_path: Path, custom_base_stem: str) -> dict[str, Path]:
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    vid_parent = video_path.resolve().parent

    if vid_parent.name.lower() in ("softsub", "hardsub", "sub", "srt", "raw_temp"):
        movie_base_dir = vid_parent.parent
    elif vid_parent == workspace:
        safe_name = re.sub(r'[<>:"/\\|?*]', "", custom_base_stem).strip().replace(" ", ".")
        movie_base_dir = workspace / (safe_name or "Media_Output")
    else:
        movie_base_dir = vid_parent

    folders = {
        "base": movie_base_dir,
        "softsub": movie_base_dir / "SoftSub",
        "hardsub": movie_base_dir / "Hardsub",
        "sub": movie_base_dir / "srt",
    }
    for p in folders.values():
        p.mkdir(parents=True, exist_ok=True)
    return folders


def _get_sub_upload_dir_without_creating_3_folders(video_path: Path) -> Path:
    vid_parent = video_path.resolve().parent
    for sub_folder_name in ("srt/FA", "srt", "sub"):
        cand = vid_parent / sub_folder_name
        if cand.is_dir():
            return cand
        if vid_parent.parent and (vid_parent.parent / sub_folder_name).is_dir():
            return vid_parent.parent / sub_folder_name
    return vid_parent


def _find_local_subtitles_for_video(video_path: Path) -> list[Path]:
    vid_parent = video_path.resolve().parent
    base_dir = vid_parent.parent if vid_parent.name.lower() in ("softsub", "hardsub", "sub", "srt") else vid_parent
    search_dirs = [
        base_dir / "srt" / "FA",
        base_dir / "srt" / "EN",
        base_dir / "srt",
        base_dir / "sub",
        base_dir,
        vid_parent,
    ]
    found: list[Path] = []
    seen: set[str] = set()

    for d in search_dirs:
        if not d.exists():
            continue
        for f in sorted(d.iterdir(), key=lambda x: x.name.lower()):
            if (
                    f.is_file()
                    and f.suffix.lower() in (".srt", ".ass", ".ssa")
                    and not f.name.startswith("_temp_")
                    and not f.name.startswith("_soft_clean_")
            ):
                resolved_str = str(f.resolve())
                if resolved_str not in seen:
                    seen.add(resolved_str)
                    found.append(f.resolve())
    return found


def _local_english_for_video(video: Path) -> Path | None:
    season = AutomationService.extract_season_num_from_dir(video.parent)
    episode = AutomationService.extract_episode_tag(video.name, fallback_season=season)
    candidates = _find_local_subtitles_for_video(video)
    if AutomationService.SEASON_DIR_REGEX.match(video.parent.parent.name) or re.search(
        r"fullhd|(?:480|720|1080|2160)p|raw_temp", video.parent.name, re.I
    ):
        candidates.extend(_find_local_subtitles_for_video(video.parent.parent / video.name))
    matches = []
    for sub in dict.fromkeys(candidates):
        if not (AutomationService._is_english_subtitle_filename(sub.name)
                or sub.parent.name.casefold() in {"en", "eng", "english"}):
            continue
        if AutomationService.extract_episode_tag(sub.name, fallback_season=season) != episode:
            continue
        if sub.stat().st_size:
            if sub.stem.casefold().startswith(video.stem.casefold() + "."):
                return sub
            matches.append(sub)
    return matches[0] if len(matches) == 1 else None


def _format_current_filenames_prompt(data: dict) -> str:
    target_videos = [Path(p) for p in data.get("target_videos", [])]
    if len(target_videos) == 1:
        v_file = target_videos[0]
        mono_info = (
            f"📄 **نام فعلی فایل اصلی (برای کپی لمس کنید):**\n"
            f"`{v_file.name}`\n"
            f"🔹 نام بدون پسوند:\n"
            f"`{v_file.stem}`\n\n"
        )
        rule_hint = "✏️ **نام جدید فایل خروجی** را ارسال کنید (یا عدد `1` را بفرستید تا با همان نام فعلی و پسوند `.SoftSub.EBTV` / `.HardSub.EBTV` ذخیره شود):"
    else:
        joined = "\n".join([f"`{i + 1:02d}.` `{v.name}`" for i, v in enumerate(target_videos[:15])])
        mono_info = f"📄 **نام فعلی فایل‌های انتخاب شده ({len(target_videos)} فایل):**\n{joined}\n\n"
        rule_hint = (
            "✏️ **الگوی نام جدید** را ارسال کنید (یا عدد `1` برای حفظ نام‌های فعلی):\n"
            "• اگر علامت `*` بگذارید (مثلاً `Series.S01E*.1080p`)، از `01` شماره‌گذاری می‌شود.\n"
            "• اگر `*` نگذارید، شماره‌های `01`، `02` و... در انتهای نام اضافه می‌شوند:"
        )

    return f"{mono_info}{rule_hint}"


async def _render_sub_folder_browser(
        call: CallbackQuery,
        state: FSMContext,
        browse_dir: Path,
        page: int = 0
):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    AutomationService.ensure_workspace_root_categories()
    browse_dir = browse_dir.resolve()
    browse_dir.mkdir(parents=True, exist_ok=True)

    folders = sorted(
        [p for p in browse_dir.iterdir() if p.is_dir() and not p.name.startswith("_") and p.name != "browser_profile"],
        key=lambda x: x.name.lower()
    )
    videos = DownloaderService.find_video_files(browse_dir, recursive=False)

    combined: list[tuple[str, int, Path]] = (
            [("dir", i, f) for i, f in enumerate(folders)]
            + [("vid", i, v) for i, v in enumerate(videos)]
    )
    total_items = len(combined)
    total_pages = max(1, math.ceil(total_items / BROWSER_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * BROWSER_PAGE_SIZE
    end_idx = start_idx + BROWSER_PAGE_SIZE

    data = await state.get_data()
    selected_paths = set(data.get("selected_video_paths", []))

    await state.update_data(
        sub_browse_dir=str(browse_dir),
        sub_dir_folders=[str(f.resolve()) for f in folders],
        sub_dir_videos=[str(v.resolve()) for v in videos],
        selected_video_paths=list(selected_paths),
        sub_browse_page=page
    )

    is_root = (browse_dir == workspace)

    full_lines = []
    for kind, orig_idx, path_obj in combined[start_idx:end_idx]:
        if kind == "dir":
            full_lines.append(f"`[{orig_idx + 1}]` 📁 `{path_obj.name}`")
        else:
            is_sel = str(path_obj.resolve()) in selected_paths
            mark = "✅" if is_sel else "⬜"
            size_mb = path_obj.stat().st_size / (1024 * 1024)
            full_lines.append(f"{mark} `[F{orig_idx + 1}]` 🎬 `{path_obj.name}` _({size_mb:.1f} MB)_")

    details_block = "\n".join(full_lines) if full_lines else "_(در این مسیر پوشه یا فایل ویدئویی وجود ندارد)_"
    page_badge = f" (صفحه {page + 1} از {total_pages} - کل: {total_items})" if total_pages > 1 else ""

    msg_text = (
        f"🎬 **انتخاب دستی فیلم‌ها (سافت‌ساب / هاردساب فارسی / انکود با `movie.ass`){page_badge}**\n"
        f"📂 مسیر فعلی:\n`{browse_dir}`\n"
        f"✅ کل فایل‌های انتخاب شده: `{len(selected_paths)}` فایل\n\n"
        f"📋 **نام کامل پوشه‌ها و فایل‌های این صفحه:**\n{details_block}\n\n"
        "فایل‌های مورد نظر را تیک بزنید و سپس دکمه **«➡️ ادامه و انتخاب نوع عملیات»** را بزنید:"
    )

    await call.message.edit_text(
        msg_text[:4000],
        reply_markup=subtitle_folder_browser_kb(folders, videos, selected_paths, is_root, page=page),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "menu:sub_to_files")
async def cb_sub_to_files_start(call: CallbackQuery, state: FSMContext):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await state.set_state(SubtitleStates.selecting_target_videos)
    await state.update_data(selected_video_paths=[], operation_mode=None, custom_output_dir=None, sub_browse_page=0)
    await _render_sub_folder_browser(call, state, workspace, page=0)


@router.callback_query(SubtitleStates.selecting_target_videos, F.data.startswith("subnav:page:"))
async def cb_subnav_change_page(call: CallbackQuery, state: FSMContext):
    page = int(call.data.split(":")[2])
    data = await state.get_data()
    curr = Path(data.get("sub_browse_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await _render_sub_folder_browser(call, state, curr, page=page)


@router.callback_query(SubtitleStates.selecting_target_videos, F.data.startswith("subnav:dir:"))
async def cb_subnav_open_dir(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    folders = data.get("sub_dir_folders", [])
    if idx < len(folders):
        await _render_sub_folder_browser(call, state, Path(folders[idx]), page=0)


@router.callback_query(SubtitleStates.selecting_target_videos, F.data == "subnav:up")
async def cb_subnav_up(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr = Path(data.get("sub_browse_dir", cfg.get("paths", "workspace_dir"))).resolve()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent = curr.parent if curr != workspace else workspace
    await _render_sub_folder_browser(call, state, parent, page=0)


@router.callback_query(SubtitleStates.selecting_target_videos, F.data.startswith("subnav:vid:"))
async def cb_subnav_toggle_video(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    videos = data.get("sub_dir_videos", [])
    if idx >= len(videos):
        return
    vid_str = str(Path(videos[idx]).resolve())
    selected_paths = set(data.get("selected_video_paths", []))

    if vid_str in selected_paths:
        selected_paths.remove(vid_str)
    else:
        selected_paths.add(vid_str)

    await state.update_data(selected_video_paths=list(selected_paths))
    curr = Path(data.get("sub_browse_dir", cfg.get("paths", "workspace_dir")))
    await _render_sub_folder_browser(call, state, curr, page=data.get("sub_browse_page", 0))


@router.callback_query(SubtitleStates.selecting_target_videos, F.data == "subnav:sel_all")
async def cb_subnav_select_all_in_folder(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    videos = [str(Path(v).resolve()) for v in data.get("sub_dir_videos", [])]
    selected_paths = set(data.get("selected_video_paths", []))

    if all(v in selected_paths for v in videos):
        for v in videos:
            selected_paths.discard(v)
    else:
        for v in videos:
            selected_paths.add(v)

    await state.update_data(selected_video_paths=list(selected_paths))
    curr = Path(data.get("sub_browse_dir", cfg.get("paths", "workspace_dir")))
    await _render_sub_folder_browser(call, state, curr, page=data.get("sub_browse_page", 0))


@router.callback_query(SubtitleStates.selecting_target_videos, F.data == "mvact:proceed")
async def cb_proceed_to_subs(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sel = sorted(data.get("selected_video_paths", []), key=_natural_sort_key)
    if not sel:
        return await call.answer("⚠️ حداقل یک فایل ویدئویی را از داخل پوشه‌ها تیک بزنید!", show_alert=True)

    await state.update_data(target_videos=sel, fa_sub_path=None, en_sub_path=None)
    await state.set_state(SubtitleStates.waiting_manual_initial_mode)
    await call.message.edit_text(
        f"✅ تعداد **`{len(sel)}` فایل ویدئویی** انتخاب شد.\n\n"
        "👇 **چه عملیاتی می‌خواهید روی این فایل‌ها انجام شود؟**\n"
        "• اگر **«🎬 انکود با movie.ass»** را انتخاب کنید، بدون نیاز به آپلود زیرنویس، مستقیماً با فایل `movie.ass` و حفظ سافت‌ساب انگلیسی در پوشه‌های `1080p-EBTV` / `720p-EBTV` / `480p-EBTV` انکود می‌شوند.",
        reply_markup=subtitle_mode_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(SubtitleStates.waiting_manual_initial_mode, F.data.startswith("submode:"))
async def cb_manual_initial_mode_chosen(call: CallbackQuery, state: FSMContext):
    mode = call.data.split(":")[1]
    await state.update_data(operation_mode=mode)

    if mode == "encode_ass":
        return await _prompt_manual_encode_ass_qualities(call, state)

    await _prompt_fa_subtitle_step(call, state)


async def _prompt_manual_encode_ass_qualities(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    target_videos = [Path(p) for p in data["target_videos"]]
    default_quals = ["1080p", "720p", "480p"]
    await state.set_state(SubtitleStates.waiting_manual_encode_ass_qualities)
    await state.update_data(
        menc_selected_qualities=default_quals,
        menc_auto_upload=True
    )

    logo_path = AutomationService.get_movie_ass_logo_path()
    logo_status = f"✅ موجود (`{logo_path}`)" if logo_path.exists() else f"❌ یافت نشد (`{logo_path}`)"
    vids_preview = "\n".join([f"• `{v.name}`" for v in target_videos[:10]])

    await call.message.edit_text(
        f"🎬 **انکود اختصاصی با `movie.ass` (بدون نیاز به زیرنویس فارسی)**\n\n"
        f"🎨 وضعیت فایل `movie.ass`: {logo_status}\n"
        f"🇬🇧 زیرنویس انگلیسی داخل فایل فیلم به صورت خودکار **سافت‌ساب** می‌شود.\n"
        f"📂 مسیر ذخیره خروجی‌ها: پوشه‌های `1080p-EBTV` (با تگ `6CH`)، `720p-EBTV` و `480p-EBTV`\n\n"
        f"🎞 **فایل‌های ورودی (`{len(target_videos)}` فایل):**\n{vids_preview}\n\n"
        "👇 کیفیت‌های مورد نظر برای انکود را انتخاب کنید:",
        reply_markup=manual_encode_ass_qualities_kb(set(default_quals), auto_upload=True),
        parse_mode="Markdown"
    )


@router.callback_query(SubtitleStates.waiting_manual_encode_ass_qualities, F.data.startswith("menc_q:"))
async def cb_manual_encode_ass_action(call: CallbackQuery, state: FSMContext):
    action = call.data.split(":", 1)[1]
    data = await state.get_data()
    sel_q = set(data.get("menc_selected_qualities", ["1080p", "720p", "480p"]))
    auto_up = bool(data.get("menc_auto_upload", True))

    if action.startswith("toggle:"):
        q = action.split(":")[1]
        sel_q.remove(q) if q in sel_q else sel_q.add(q)
    elif action == "all":
        sel_q = {"1080p", "720p", "480p"}
    elif action == "toggle_upload":
        auto_up = not auto_up
    elif action == "launch":
        if not sel_q:
            return await call.answer("⚠️ حداقل یک کیفیت را انتخاب کنید!", show_alert=True)
        target_videos = [Path(p) for p in data["target_videos"]]
        enc_targets = AutomationService.build_manual_encode_ass_targets(target_videos, list(sel_q))
        brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")

        scheduled_lines = []
        for ht in enc_targets:
            ht.output_dir.mkdir(parents=True, exist_ok=True)
            t_enc = await queue_engine.add_task(
                "handbrake",
                f"Encode-ASS [{ht.quality_tag}]: {ht.output_file.name}",
                AutomationService.run_hardsub_or_encode_and_optional_upload,
                ht,
                None,
                None,
                brand,
                auto_up
            )
            scheduled_lines.append(f"🎬 `{ht.output_dir.name}/{ht.output_file.name}` (`{t_enc.task_id}`)")

        await state.clear()
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="📊 مشاهده صف و تغییر اولویت‌ها", callback_data="menu:queues"))
        kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))

        return await call.message.edit_text(
            f"✅ تعداد **`{len(scheduled_lines)}` تسک انکود با `movie.ass`** در صف قرار گرفت!\n\n"
            + "\n".join(scheduled_lines[:15]),
            reply_markup=kb.as_markup(),
            parse_mode="Markdown"
        )

    await state.update_data(menc_selected_qualities=list(sel_q), menc_auto_upload=auto_up)
    await call.message.edit_reply_markup(
        reply_markup=manual_encode_ass_qualities_kb(sel_q, auto_upload=auto_up)
    )


async def _after_fa_subtitle_chosen(
        msg_or_call: Message | CallbackQuery,
        state: FSMContext,
        chosen_fa_sub: Path
):
    SubtitleService.normalize_subtitle_file(chosen_fa_sub)
    await state.update_data(fa_sub_path=str(chosen_fa_sub))
    data = await state.get_data()
    op_mode = data.get("operation_mode")
    ext_low = chosen_fa_sub.suffix.lower()

    first_vid = Path(data["target_videos"][0]).resolve()
    cat = AutomationService.detect_category_from_path(first_vid)

    # اگر انیمه است و فایل زیرنویس .ass است: نسخه .srt را در پوشه srt بساز و مرحله زیرنویس انگلیسی را رد کن!
    if cat == "Anime":
        season_dir = first_vid.parent.parent if first_vid.parent.name.lower() != "anime" else first_vid.parent
        srt_dir = season_dir / "srt"
        srt_dir.mkdir(parents=True, exist_ok=True)
        if chosen_fa_sub.parent.resolve() != srt_dir.resolve():
            dest_sub = srt_dir / chosen_fa_sub.name
            shutil.copy2(chosen_fa_sub, dest_sub)
            chosen_fa_sub = dest_sub
            await state.update_data(fa_sub_path=str(chosen_fa_sub))
        if ext_low in (".ass", ".ssa"):
            SubtitleService.convert_ass_to_srt_file(chosen_fa_sub, srt_dir / f"{chosen_fa_sub.stem}.srt")

        await state.update_data(en_sub_path=None)
        await state.set_state(SubtitleStates.waiting_sync_choice)
        text = (
                f"🎌 **زیرنویس انیمه (`{chosen_fa_sub.name}`) آماده شد!**\n"
                + ("✅ نسخه تبدیل‌شده `.srt` نیز در پوشه `srt` ساخته شد.\n\n" if ext_low in (".ass", ".ssa") else "\n")
                + "🔄 **مرحله سینک (هماهنگ‌سازی) زیرنویس قبل از پردازش:**"
        )
        kb = sync_options_kb()
        if isinstance(msg_or_call, CallbackQuery):
            return await msg_or_call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
        return await msg_or_call.answer(text, reply_markup=kb, parse_mode="Markdown")


    videos = [Path(path) for path in data["target_videos"]]
    for video in videos:
        if _local_english_for_video(video):
            continue
        if not await MKVService.preferred_english_track(video, text_only=video.suffix.lower() == ".mp4"):
            return await _prompt_en_subtitle_step(msg_or_call, state)
    await state.update_data(en_sub_path=None)
    await state.set_state(SubtitleStates.waiting_sync_choice)
    message = msg_or_call.message if isinstance(msg_or_call, CallbackQuery) else msg_or_call
    send = message.edit_text if isinstance(msg_or_call, CallbackQuery) else message.answer
    await send("زیرنویس انگلیسی برای هر فایل آماده است. روش سینک زیرنویس فارسی را انتخاب کنید.",
               reply_markup=sync_options_kb())


async def _prompt_fa_subtitle_step(msg_or_call: Message | CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sorted_targets = sorted(data["target_videos"], key=_natural_sort_key)
    await state.update_data(target_videos=sorted_targets, custom_output_dir=None)

    first_video = Path(sorted_targets[0])
    local_subs = _find_local_subtitles_for_video(first_video)
    await state.update_data(local_sub_candidates=[str(p) for p in local_subs])
    await state.set_state(SubtitleStates.waiting_fa_subtitle)

    text = (
        f"🎬 **تعداد فیلم‌های انتخاب شده:** `{len(sorted_targets)}` فایل\n"
        f"📄 اولین فایل: `{first_video.name}`\n"
        f"📂 زیرنویس‌های موجود در پوشه فیلم / `srt`: **`{len(local_subs)}` فایل**\n\n"
        "🇮🇷 **مرحله ۱: زیرنویس فارسی**\n"
        "می‌توانید زیرنویس فارسی را از داخل پوشه انتخاب کنید، یا فایل جدید (`.srt` / `.ass` / `.zip` / `.rar`) آپلود نمایید:"
    )
    kb = subtitle_source_kb("fa", len(local_subs))
    if isinstance(msg_or_call, CallbackQuery):
        await msg_or_call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
    else:
        await msg_or_call.answer(text, reply_markup=kb, parse_mode="Markdown")


async def _prompt_en_subtitle_step(msg_or_call: Message | CallbackQuery, state: FSMContext, prefix_note: str = ""):
    data = await state.get_data()
    first_video = Path(data["target_videos"][0])
    local_subs = _find_local_subtitles_for_video(first_video)
    await state.update_data(local_sub_candidates=[str(p) for p in local_subs])
    await state.set_state(SubtitleStates.waiting_en_subtitle)

    text = (
        f"{prefix_note}"
        "🇬🇧 **مرحله ۲: زیرنویس انگلیسی**\n"
        "می‌توانید زیرنویس انگلیسی را از داخل پوشه انتخاب کنید، فایل جدید (`.srt` / `.ass` / `.zip` / `.rar`) بفرستید و یا رد کنید:"
    )
    kb = subtitle_source_kb("en", len(local_subs))
    if isinstance(msg_or_call, CallbackQuery):
        await msg_or_call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
    else:
        await msg_or_call.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.callback_query(F.data.startswith("subscan:"))
async def cb_scan_directory_for_subs(call: CallbackQuery, state: FSMContext):
    lang = call.data.split(":")[1]
    data = await state.get_data()
    first_video = Path(data["target_videos"][0])
    local_subs = _find_local_subtitles_for_video(first_video)
    await state.update_data(local_sub_candidates=[str(p) for p in local_subs])

    lang_label = "فارسی" if lang == "fa" else "انگلیسی"
    if not local_subs:
        return await call.answer(
            "❌ هیچ فایل زیرنویسی (.srt / .ass) در پوشه srt یا کنار فیلم پیدا نشد! لطفاً گزینه آپلود را بزنید.",
            show_alert=True
        )

    sub_lines = [f"`[{i + 1}]` 📄 `{p.name}`" for i, p in enumerate(local_subs[:20])]
    full_subs_block = "\n".join(sub_lines)

    await call.message.edit_text(
        f"📂 **لیست کامل زیرنویس‌های موجود در پوشه فیلم و `srt/`:**\n"
        f"{full_subs_block}\n\n"
        f"کدام فایل به عنوان **زیرنویس {lang_label}** استفاده شود؟",
        reply_markup=subtitle_file_found_kb(lang, local_subs),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("subfile:"))
async def cb_select_existing_sub_file(call: CallbackQuery, state: FSMContext):
    _, lang, idx_str = call.data.split(":")
    idx = int(idx_str)
    data = await state.get_data()
    candidates = data.get("local_sub_candidates", [])
    if idx >= len(candidates):
        return await call.answer("⚠️ فایل یافت نشد.", show_alert=True)

    chosen_sub = Path(candidates[idx])
    if chosen_sub.suffix.lower() == ".srt":
        SubtitleService.normalize_srt_utf8(chosen_sub)

    if lang == "fa":
        await _after_fa_subtitle_chosen(call, state, chosen_sub)
    else:
        await state.update_data(en_sub_path=str(chosen_sub))
        await state.set_state(SubtitleStates.waiting_sync_choice)
        await call.message.edit_text(
            f"✅ زیرنویس انگلیسی انتخاب شد:\n`{chosen_sub.name}`\n\n"
            "🔄 **مرحله سینک (هماهنگ‌سازی) زیرنویس قبل از پردازش:**\n"
            "چگونه می‌خواهید تایمینگ زیرنویس با فیلم سینک شود؟",
            reply_markup=sync_options_kb(),
            parse_mode="Markdown"
        )


@router.callback_query(F.data.startswith("subupload:"))
async def cb_ask_upload_sub(call: CallbackQuery, state: FSMContext):
    lang = call.data.split(":")[1]
    if lang == "fa":
        await state.set_state(SubtitleStates.waiting_fa_subtitle)
        await call.message.edit_text(
            "📤 لطفاً **فایل زیرنویس فارسی (`.srt` یا `.ass` یا فایل فشرده `.zip`/`.rar`)** را در چت ارسال کنید:",
            reply_markup=skip_or_cancel_kb("skip:fa_sub"),
            parse_mode="Markdown"
        )
    else:
        await state.set_state(SubtitleStates.waiting_en_subtitle)
        await call.message.edit_text(
            "📤 لطفاً **فایل زیرنویس انگلیسی (`.srt` یا `.ass` یا فایل فشرده `.zip`/`.rar`)** را در چت ارسال کنید:",
            reply_markup=skip_or_cancel_kb("skip:en_sub"),
            parse_mode="Markdown"
        )


@router.callback_query(SubtitleStates.waiting_fa_subtitle, F.data == "skip:fa_sub")
async def cb_skip_fa_sub(call: CallbackQuery, state: FSMContext):
    await _prompt_en_subtitle_step(call, state, prefix_note="⏭ زیرنویس فارسی رد شد.\n\n")


@router.message(SubtitleStates.waiting_fa_subtitle, F.document)
async def handle_fa_sub_upload(message: Message, state: FSMContext):
    data = await state.get_data()
    first_video = Path(data["target_videos"][0])
    sub_dir = _get_sub_upload_dir_without_creating_3_folders(first_video)
    sub_dir.mkdir(parents=True, exist_ok=True)

    orig_name = safe_basename(message.document.file_name, "subtitle.srt")
    raw_dest = sub_dir / f"FA_{orig_name}"
    await message.bot.download(message.document, destination=raw_dest)

    if raw_dest.suffix.lower() in SubtitleService.ARCHIVE_EXTENSIONS:
        extracted = SubtitleService.extract_archive(raw_dest, sub_dir, remove_archive=True)
        sub_files = [p for p in extracted if p.suffix.lower() in SubtitleService.SUB_EXTENSIONS]
        if not sub_files:
            return await message.answer(
                "❌ فایل فشرده اکسترکت شد اما هیچ فایل زیرنویسی داخل آن نبود! لطفاً فایل دیگری بفرستید:")
        if len(sub_files) == 1:
            await _after_fa_subtitle_chosen(message, state, sub_files[0])
            return
        await state.update_data(local_sub_candidates=[str(p) for p in sub_files])
        sub_lines = [f"`[{i + 1}]` 📄 `{p.name}`" for i, p in enumerate(sub_files[:20])]
        return await message.answer(
            f"📦 فایل فشرده اکسترکت شد و **`{len(sub_files)}` فایل زیرنویس** در آن پیدا شد:\n"
            + "\n".join(sub_lines)
            + "\n\nکدام فایل به عنوان **زیرنویس فارسی** استفاده شود؟",
            reply_markup=subtitle_file_found_kb("fa", sub_files),
            parse_mode="Markdown"
        )

    if raw_dest.suffix.lower() == ".srt":
        SubtitleService.normalize_srt_utf8(raw_dest)

    await _after_fa_subtitle_chosen(message, state, raw_dest)


@router.callback_query(SubtitleStates.waiting_en_subtitle, F.data == "skip:en_sub")
async def cb_skip_en_sub(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    has_fa = bool(data.get("fa_sub_path"))
    has_en = bool(data.get("en_sub_path"))
    preselected_mode = data.get("operation_mode")

    if not has_fa and not has_en:
        if preselected_mode == "softsub":
            return await call.answer("⚠️ برای عملیات سافت‌ساب حداقل یک زیرنویس باید انتخاب شود!", show_alert=True)
        await state.update_data(sync_mode="none", sync_offset_ms=0, operation_mode="hardsub")
        await state.set_state(SubtitleStates.waiting_custom_output_name)
        return await call.message.edit_text(
            "ℹ️ **انکود با HandBrake بدون زیرنویس**.\n\n"
            f"{_format_current_filenames_prompt(data)}",
            parse_mode="Markdown"
        )

    await state.set_state(SubtitleStates.waiting_sync_choice)
    await call.message.edit_text(
        "🔄 **مرحله سینک (هماهنگ‌سازی) زیرنویس قبل از پردازش:**\n"
        "چگونه می‌خواهید تایمینگ زیرنویس با فیلم سینک شود؟",
        reply_markup=sync_options_kb(),
        parse_mode="Markdown"
    )


@router.message(SubtitleStates.waiting_en_subtitle, F.document)
async def handle_en_sub_upload(message: Message, state: FSMContext):
    data = await state.get_data()
    first_video = Path(data["target_videos"][0])
    sub_dir = _get_sub_upload_dir_without_creating_3_folders(first_video)
    sub_dir.mkdir(parents=True, exist_ok=True)

    orig_name = safe_basename(message.document.file_name, "subtitle_en.srt")
    en_dest = sub_dir / f"EN_{orig_name}"
    await message.bot.download(message.document, destination=en_dest)

    if en_dest.suffix.lower() in SubtitleService.ARCHIVE_EXTENSIONS:
        extracted = SubtitleService.extract_archive(en_dest, sub_dir, remove_archive=True)
        sub_files = [p for p in extracted if p.suffix.lower() in SubtitleService.SUB_EXTENSIONS]
        if not sub_files:
            return await message.answer("❌ فایل فشرده اکسترکت شد اما هیچ فایل زیرنویسی داخل آن نبود! دوباره بفرستید:")
        if len(sub_files) > 1:
            await state.update_data(local_sub_candidates=[str(p) for p in sub_files])
            sub_lines = [f"`[{i + 1}]` 📄 `{p.name}`" for i, p in enumerate(sub_files[:20])]
            return await message.answer(
                f"📦 فایل فشرده اکسترکت شد و **`{len(sub_files)}` فایل زیرنویس** در آن پیدا شد:\n"
                + "\n".join(sub_lines)
                + "\n\nکدام فایل به عنوان **زیرنویس انگلیسی** استفاده شود؟",
                reply_markup=subtitle_file_found_kb("en", sub_files),
                parse_mode="Markdown"
            )
        en_dest = sub_files[0]

    if en_dest.suffix.lower() == ".srt":
        SubtitleService.normalize_srt_utf8(en_dest)

    await state.update_data(en_sub_path=str(en_dest))
    await state.set_state(SubtitleStates.waiting_sync_choice)
    await message.answer(
        f"✅ زیرنویس **انگلیسی** (`{en_dest.name}`) دریافت شد.\n\n"
        "🔄 **مرحله سینک (هماهنگ‌سازی) زیرنویس قبل از پردازش:**\n"
        "چگونه می‌خواهید تایمینگ زیرنویس فارسی با فیلم سینک شود؟",
        reply_markup=sync_options_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(SubtitleStates.waiting_sync_choice, F.data.startswith("syncopt:"))
async def cb_sync_option_selected(call: CallbackQuery, state: FSMContext):
    sync_opt = call.data.split(":")[1]
    await state.update_data(sync_mode=sync_opt, sync_offset_ms=0)

    if sync_opt == "manual":
        await state.set_state(SubtitleStates.waiting_manual_sync_ms)
        return await call.message.edit_text(
            "⏱ **شیفت زمانی دستی زیرنویس (به میلی‌ثانیه):**\n\n"
            "عدد مورد نظر را وارد کنید:\n"
            "• مثلاً `+1500` یعنی زیرنویس **۱.۵ ثانیه دیرتر** نمایش داده شود.\n"
            "• مثلاً `-800` یعنی زیرنویس **۰.۸ ثانیه زودتر** نمایش داده شود.",
            parse_mode="Markdown"
        )

    data = await state.get_data()
    await state.set_state(SubtitleStates.waiting_custom_output_name)
    await call.message.edit_text(
        _format_current_filenames_prompt(data),
        parse_mode="Markdown"
    )


@router.message(SubtitleStates.waiting_manual_sync_ms)
async def handle_manual_sync_ms(message: Message, state: FSMContext):
    try:
        offset_ms = int(message.text.strip().replace("+", ""))
    except ValueError:
        return await message.answer("⚠️ لطفاً یک عدد صحیح به میلی‌ثانیه وارد کنید (مثلاً `1500` یا `-1200`):",
                                    parse_mode="Markdown")

    await state.update_data(sync_offset_ms=offset_ms)
    data = await state.get_data()
    await state.set_state(SubtitleStates.waiting_custom_output_name)
    await message.answer(
        f"✅ شیفت زمانی `{offset_ms} ms` ثبت شد.\n\n"
        f"{_format_current_filenames_prompt(data)}",
        parse_mode="Markdown"
    )


async def _ask_output_destination_choice(msg_or_call: Message | CallbackQuery, state: FSMContext):
    await state.set_state(SubtitleStates.waiting_output_dest_choice)
    text = (
        "📂 **انتخاب پوشه مقصد برای ذخیره خروجی:**\n\n"
        "• **حالت پیش‌فرض:** ذخیره در پوشه‌های استاندارد `SoftSub` و `Hardsub`.\n"
        "• **کنار خود فیلم:** ذخیره مستقیم در همان پوشه فعلی فیلم (بدون ساخت ۳ پوشه).\n"
        "• **انتخاب پوشه مقصد دلخواه:** مرور تمام پوشه‌ها و زیرپوشه‌ها یا ساخت پوشه جدید در هر مسیر دلخواه (بدون ساخت ۳ پوشه):"
    )
    kb = output_destination_choice_kb()
    if isinstance(msg_or_call, CallbackQuery):
        await msg_or_call.message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
    else:
        await msg_or_call.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.message(SubtitleStates.waiting_custom_output_name)
async def handle_custom_output_name(message: Message, state: FSMContext):
    await state.update_data(custom_output_name=message.text.strip())
    data = await state.get_data()

    preselected_mode = data.get("operation_mode")
    if preselected_mode:
        if preselected_mode in ("hardsub", "both"):
            await state.set_state(SubtitleStates.waiting_preset_choice)
            return await message.answer(
                "🔥 لطفاً **پریست HandBrake** را از لیست زیر انتخاب کنید:",
                reply_markup=presets_kb(),
                parse_mode="Markdown"
            )
        else:
            await state.update_data(chosen_preset=None)
            return await _ask_output_destination_choice(message, state)

    await state.set_state(SubtitleStates.waiting_operation_mode)
    brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")
    await message.answer(
        f"⚙️ تمام Track Name ها و File Title روی `{brand}` تنظیم شدند.\n"
        "حالا نوع عملیات را انتخاب کنید:",
        reply_markup=subtitle_mode_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(SubtitleStates.waiting_operation_mode, F.data.startswith("submode:"))
async def cb_select_operation_mode(call: CallbackQuery, state: FSMContext):
    mode = call.data.split(":")[1]
    await state.update_data(operation_mode=mode)

    if mode == "encode_ass":
        return await _prompt_manual_encode_ass_qualities(call, state)

    if mode in ("hardsub", "both"):
        await state.set_state(SubtitleStates.waiting_preset_choice)
        return await call.message.edit_text(
            "🔥 لطفاً **پریست HandBrake** را از لیست زیر برای هاردساب انتخاب کنید:",
            reply_markup=presets_kb(),
            parse_mode="Markdown"
        )

    await state.update_data(chosen_preset=None)
    await _ask_output_destination_choice(call, state)


@router.callback_query(SubtitleStates.waiting_preset_choice, F.data.startswith("preset:"))
async def cb_select_preset_for_jobs(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[1])
    presets = HandBrakeService.list_available_presets()
    chosen_preset = presets[idx]
    await state.update_data(chosen_preset=chosen_preset)
    await _ask_output_destination_choice(call, state)


async def _render_output_dest_browser(
        call_or_msg: CallbackQuery | Message,
        state: FSMContext,
        current_dir: Path,
        page: int = 0
):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    current_dir = current_dir.resolve()
    current_dir.mkdir(parents=True, exist_ok=True)

    subfolders = sorted(
        [p for p in current_dir.iterdir() if p.is_dir() and not p.name.startswith("_") and p.name != "browser_profile"],
        key=lambda x: x.name.lower()
    )
    total_folders = len(subfolders)
    total_pages = max(1, math.ceil(total_folders / BROWSER_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * BROWSER_PAGE_SIZE
    end_idx = start_idx + BROWSER_PAGE_SIZE

    await state.set_state(SubtitleStates.browsing_output_dest_dir)
    await state.update_data(
        dest_browser_curr_dir=str(current_dir),
        dest_browser_subfolders=[str(f.resolve()) for f in subfolders],
        dest_browser_page=page
    )

    is_root = (current_dir == workspace)
    folder_lines = [
        f"`[{i + 1}]` 📁 `{subfolders[i].name}`"
        for i in range(start_idx, min(end_idx, total_folders))
    ]
    folders_block = "\n".join(folder_lines) if folder_lines else "_(زیرپوشه‌ای در این مسیر وجود ندارد)_"
    page_badge = f" (صفحه {page + 1} از {total_pages})" if total_pages > 1 else ""

    text = (
        f"📁 **انتخاب پوشه مقصد خروجی{page_badge}**\n\n"
        f"📍 **مسیر فعلی باز شده:**\n`{current_dir}`\n\n"
        f"📂 **زیرپوشه‌های این صفحه:**\n{folders_block}\n\n"
        "• برای ذخیره در همین مسیر فعلی، دکمه **«✅ ذخیره در همین پوشه»** را بزنید.\n"
        "• برای رفتن به زیرپوشه‌های بعدی، روی نام زیرپوشه کلیک کنید و یا در همینجا پوشه جدید بسازید:"
    )
    kb = output_dest_tree_browser_kb(subfolders, current_dir, is_root, page=page)

    if isinstance(call_or_msg, CallbackQuery):
        await call_or_msg.message.edit_text(text[:4000], reply_markup=kb, parse_mode="Markdown")
    else:
        await call_or_msg.answer(text[:4000], reply_markup=kb, parse_mode="Markdown")


@router.callback_query(SubtitleStates.waiting_output_dest_choice, F.data == "outdest:default")
async def cb_outdest_default(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.update_data(custom_output_dir=None)
    await _schedule_subtitle_jobs(call, state, chosen_preset=data.get("chosen_preset"))


@router.callback_query(SubtitleStates.waiting_output_dest_choice, F.data == "outdest:same_dir")
async def cb_outdest_same_dir(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    first_vid = Path(data["target_videos"][0]).resolve()
    await state.update_data(custom_output_dir=str(first_vid.parent))
    await _schedule_subtitle_jobs(call, state, chosen_preset=data.get("chosen_preset"))


@router.callback_query(SubtitleStates.waiting_output_dest_choice, F.data == "outdest:browse")
async def cb_outdest_start_browse(call: CallbackQuery, state: FSMContext):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await _render_output_dest_browser(call, state, workspace, page=0)


@router.callback_query(SubtitleStates.browsing_output_dest_dir, F.data.startswith("destnav:page:"))
async def cb_destnav_change_page(call: CallbackQuery, state: FSMContext):
    page = int(call.data.split(":")[2])
    data = await state.get_data()
    curr = Path(data.get("dest_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await _render_output_dest_browser(call, state, curr, page=page)


@router.callback_query(SubtitleStates.browsing_output_dest_dir, F.data.startswith("destnav:open:"))
async def cb_destnav_open_subfolder(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    subfolders = data.get("dest_browser_subfolders", [])
    if idx < len(subfolders):
        await _render_output_dest_browser(call, state, Path(subfolders[idx]), page=0)


@router.callback_query(SubtitleStates.browsing_output_dest_dir, F.data == "destnav:up")
async def cb_destnav_up(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr = Path(data.get("dest_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent = curr.parent if curr != workspace else workspace
    await _render_output_dest_browser(call, state, parent, page=0)


@router.callback_query(SubtitleStates.browsing_output_dest_dir, F.data == "destnav:select_here")
async def cb_destnav_select_here(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = data.get("dest_browser_curr_dir", cfg.get("paths", "workspace_dir"))
    await state.update_data(custom_output_dir=curr_dir)
    await _schedule_subtitle_jobs(call, state, chosen_preset=data.get("chosen_preset"))


@router.callback_query(SubtitleStates.browsing_output_dest_dir, F.data == "destnav:mkdir_here")
async def cb_destnav_mkdir_here(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = data.get("dest_browser_curr_dir", cfg.get("paths", "workspace_dir"))
    await state.set_state(SubtitleStates.waiting_new_dest_subfolder_name)

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔙 بازگشت به مرورگر پوشه", callback_data="outdest:browse_resume"))
    await call.message.edit_text(
        f"➕ **ساخت پوشه جدید در مسیر:**\n`{curr_dir}`\n\n"
        "✏️ لطفاً **نام پوشه جدید** را ارسال کنید (این پوشه بدون ۳ پوشه اضافی ساخته می‌شود و مستقیماً وارد آن می‌شوید):",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "outdest:browse_resume")
async def cb_outdest_browse_resume(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = Path(data.get("dest_browser_curr_dir", cfg.get("paths", "workspace_dir")))
    await _render_output_dest_browser(call, state, curr_dir, page=data.get("dest_browser_page", 0))


@router.message(SubtitleStates.waiting_new_dest_subfolder_name)
async def handle_new_dest_subfolder_name(message: Message, state: FSMContext):
    raw_name = re.sub(r'[<>:"/\\|?*]', "", (message.text or "").strip()).strip()
    if not raw_name or safe_basename(raw_name) != raw_name:
        return await message.answer("⚠️ نام پوشه معتبر نیست. لطفاً دوباره ارسال کنید:")

    data = await state.get_data()
    curr_dir = Path(data.get("dest_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    new_dir = curr_dir / raw_name
    new_dir.mkdir(parents=True, exist_ok=True)

    await message.answer(f"✅ پوشه `{new_dir.name}` ساخته شد و وارد آن شدید!", parse_mode="Markdown")
    await _render_output_dest_browser(message, state, new_dir, page=0)


async def _build_and_enqueue_jobs(data: dict, chosen_preset: dict | None, review_candidates=None) -> list[str]:
    target_videos = [Path(p) for p in data["target_videos"]]
    fa_sub = Path(data["fa_sub_path"]) if data.get("fa_sub_path") else None
    en_sub = Path(data["en_sub_path"]) if data.get("en_sub_path") else None
    custom_name = data.get("custom_output_name", "1")
    mode = data.get("operation_mode", "softsub")
    sync_mode = data.get("sync_mode", "none")
    sync_offset_ms = int(data.get("sync_offset_ms", 0))
    custom_output_dir = data.get("custom_output_dir")
    brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")

    fa_error = ""
    if fa_sub is not None:
        try:
            fa_sub = MKVService.validate_subtitle_file(fa_sub, "زیرنویس فارسی")
        except (OSError, ValueError) as exc:
            fa_error = str(exc)
            fa_sub = None
    if en_sub is not None:
        try:
            en_sub = MKVService.validate_subtitle_file(en_sub, "زیرنویس انگلیسی")
        except (OSError, ValueError):
            en_sub = None

    target_episode_tags = {
        tag for video in target_videos
        if (tag := AutomationService.extract_episode_tag(
            video.name,
            fallback_season=AutomationService.extract_season_num_from_dir(video.parent),
        ))
    }
    # Resolution variants with the same explicit title share a movie subtitle.
    movie_titles = set()
    for video in target_videos:
        quality = AutomationService.QUALITY_TAG.search(video.stem)
        title = video.stem[:quality.start()] if quality else video.stem
        title = AutomationService.format_clean_title(title) if title.strip(" ._-") else ""
        movie_titles.add((re.sub(r"[\W_]+", " ", title.casefold()).strip(),
                          AutomationService.extract_media_year(video.stem)))
    ambiguous_movies = len(target_videos) > 1 and (len(movie_titles) != 1 or not all(name for name, _ in movie_titles))

    scheduled_ids = []
    total_vids = len(target_videos)

    for idx, vid in enumerate(target_videos, start=1):
        base_stem = _build_numbered_stem(custom_name, vid, idx, total_vids)
        fallback_season = AutomationService.extract_season_num_from_dir(vid.parent)
        video_ep = AutomationService.extract_episode_tag(vid.name, fallback_season=fallback_season)
        video_fa_sub = fa_sub
        video_en_sub = en_sub
        expected_batch_episode = (
            next(iter(target_episode_tags)) if len(target_episode_tags) == 1 else None
        )
        if video_fa_sub:
            sub_ep = AutomationService.extract_episode_tag(video_fa_sub.name, fallback_season=fallback_season)
            if video_ep:
                if sub_ep and sub_ep != video_ep:
                    video_fa_sub = None
                elif not sub_ep and len(target_episode_tags) > 1:
                    video_fa_sub = None
            elif len(target_episode_tags) > 1:
                video_fa_sub = None
            elif not target_episode_tags and ambiguous_movies:
                # Multiple videos with no reliable episode identity must not
                # share one subtitle by guesswork.
                video_fa_sub = None
            elif expected_batch_episode and sub_ep and sub_ep != expected_batch_episode:
                video_fa_sub = None

        if video_en_sub:
            en_ep = AutomationService.extract_episode_tag(video_en_sub.name, fallback_season=fallback_season)
            if video_ep:
                if en_ep and en_ep != video_ep:
                    video_en_sub = None
                elif not en_ep and len(target_episode_tags) > 1:
                    video_en_sub = None
            elif len(target_episode_tags) > 1:
                video_en_sub = None
            elif not target_episode_tags and ambiguous_movies:
                video_en_sub = None
            elif expected_batch_episode and en_ep and en_ep != expected_batch_episode:
                video_en_sub = None

        aligned = data.get("timing_subtitles", {}).get(str(vid.resolve()))
        if review_candidates is not None:
            if video_fa_sub:
                review_episode = video_ep or AutomationService.extract_episode_tag(
                    video_fa_sub.name, fallback_season=fallback_season,
                )
                review_candidates.append((review_episode or "MOVIE", vid, video_fa_sub))
            continue

        if aligned and video_fa_sub:
            video_fa_sub = Path(aligned)
        video_sync_mode = "reviewed" if aligned else sync_mode
        video_offset = 0 if aligned else sync_offset_ms

        if video_en_sub is None:
            video_en_sub = _local_english_for_video(vid)

        if custom_output_dir:
            out_dir = Path(custom_output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            soft_dir = out_dir
            hard_dir = out_dir
        else:
            dirs = _resolve_media_dirs(vid, base_stem)
            soft_dir = dirs["softsub"]
            hard_dir = dirs["hardsub"]

        if mode in ("softsub", "both") and video_fa_sub and video_fa_sub.is_file():
            soft_ext = ".mp4" if vid.suffix.lower() == ".mp4" else ".mkv"
            soft_out = soft_dir / f"{base_stem}.SoftSub.EBTV{soft_ext}"
            t_soft = await queue_engine.add_task(
                "mkvtoolnix",
                f"SoftSub: {soft_out.name}",
                MKVService.merge_softsub,
                vid,
                soft_out,
                video_fa_sub,
                video_en_sub,
                True,
                brand,
                video_sync_mode,
                video_offset,
                require_fa_sub=True,
            )
            scheduled_ids.append(f"📎 SoftSub (`{soft_out.name}` در `{soft_dir.name}/`): `{t_soft.task_id}`")
        elif mode in ("softsub", "both"):
            reason = fa_error or "زیرنویس فارسی این قسمت پیدا نشد یا با شماره قسمت تطبیق ندارد."
            scheduled_ids.append(f"⏭ SoftSub برای `{vid.name}` اجرا نشد: {reason}")

        if mode in ("hardsub", "both") and chosen_preset and video_fa_sub and video_fa_sub.is_file():
            hard_out = hard_dir / f"{base_stem}.HardSub.EBTV{HandBrakeService.OUTPUT_SUFFIX}"
            primary_sub = video_fa_sub
            is_fa_ass = bool(video_fa_sub and video_fa_sub.suffix.lower() in (".ass", ".ssa"))
            secondary_sub = video_en_sub if is_fa_ass else None

            t_hard = await queue_engine.add_task(
                "handbrake",
                f"HardSub ({chosen_preset['name']}): {hard_out.name}",
                HandBrakeService.encode_hardsub,
                vid,
                primary_sub,
                hard_out,
                chosen_preset["file"],
                chosen_preset["name"],
                secondary_sub,
                video_sync_mode,
                video_offset
            )
            scheduled_ids.append(f"🔥 HardSub (`{hard_out.name}` در `{hard_dir.name}/`): `{t_hard.task_id}`")
        elif mode in ("hardsub", "both") and chosen_preset:
            reason = fa_error or "زیرنویس فارسی این قسمت پیدا نشد یا با شماره قسمت تطبیق ندارد."
            scheduled_ids.append(f"⏭ HardSub برای `{vid.name}` اجرا نشد: {reason}")

    if not scheduled_ids:
        scheduled_ids.append("⏭ هیچ فایل معتبری برای اجرای SoftSub/HardSub انتخاب نشد.")
    return scheduled_ids


async def _schedule_subtitle_jobs(call: CallbackQuery, state: FSMContext, chosen_preset: dict | None, approved=None):
    data = await state.get_data()
    candidates = []
    await _build_and_enqueue_jobs(data, chosen_preset, review_candidates=candidates)
    offset = int(data.get("sync_offset_ms", 0)) if data.get("sync_mode") == "manual" and Path(data.get("fa_sub_path") or "").suffix.lower() == ".srt" else 0
    if await _review_next(call, state, candidates, ["manual", chosen_preset], approved or [], offset):
        return
    brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")
    scheduled_ids = await _build_and_enqueue_jobs(data, chosen_preset)
    await state.clear()
    summary_text = "\n".join(scheduled_ids)
    await call.message.edit_text(
        f"✅ عملیات با تگ `{brand}` در صف قرار گرفت!\n\n{summary_text}",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "vact:extract_sub")
async def cb_extract_sub_list(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sel_files = data.get("fm_selected_files", [])
    video_path = Path(sel_files[0]) if sel_files else Path(data["selected_video"])
    tracks = await MKVService.list_subtitle_tracks(video_path)
    if not tracks:
        return await call.answer("❌ هیچ زیرنویسی داخل این فایل پیدا نشد!", show_alert=True)

    kb = InlineKeyboardBuilder()
    for t in tracks:
        kb.button(
            text=f"Track #{t['id']} | {t['language']} | {t['track_name']} ({t['codec']})",
            callback_data=f"exttrack:{t['id']}:{t['codec']}"
        )
    kb.adjust(1)
    await call.message.edit_text("📤 کدام ترک زیرنویس استخراج شود؟", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("exttrack:"))
async def cb_extract_sub_run(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    track_id = int(parts[1])
    codec_low = parts[2].lower() if len(parts) > 2 else "srt"

    data = await state.get_data()
    sel_files = data.get("fm_selected_files", [])
    video_path = Path(sel_files[0]) if sel_files else Path(data["selected_video"])

    ext = ".ass" if ("ass" in codec_low or "ssa" in codec_low) else ".srt"
    out_sub = video_path.with_name(f"{video_path.stem}_track{track_id}{ext}")

    await call.message.edit_text("⏳ در حال استخراج و استانداردسازی زیرنویس برای موبایل و دسکتاپ...",
                                 parse_mode="Markdown")
    await MKVService.extract_subtitle_track(video_path, track_id, out_sub)
    SubtitleService.normalize_subtitle_file(out_sub)

    await call.message.answer_document(
        FSInputFile(out_sub),
        caption=f"✅ زیرنویس استخراج و استانداردسازی شد:\n`{out_sub.name}`",
        parse_mode="Markdown"
    )

    # اگر فایل استخراج‌شده .ass بود، یک نسخه تبدیل‌شده و تمیز .srt هم کنارش برای راحتی ادیت در موبایل بفرست
    if ext == ".ass":
        srt_copy = out_sub.with_suffix(".srt")
        SubtitleService.convert_ass_to_srt_file(out_sub, srt_copy)
        await call.message.answer_document(
            FSInputFile(srt_copy),
            caption=f"📱 نسخه تبدیل‌شده به **SRT استاندارد** (مخصوص ادیت در موبایل):\n`{srt_copy.name}`",
            parse_mode="Markdown"
        )


@router.callback_query(
    F.data.in_({"vact:softsub", "vact:hardsub", "vact:encode_ass", "vact:full_auto", "fact:batch_sub"}))
async def cb_single_or_batch_video_sub_flow(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if call.data == "vact:full_auto":
        vid = Path(data["selected_video"]).resolve()
        ep_tag = AutomationService.extract_episode_tag(vid.name)
        target_dir = vid.parent.parent if ep_tag and vid.parent.name.lower() != "workspace" else vid.parent
        return await _init_smart_auto_batch(call, state, target_dir, [ep_tag] if ep_tag else [])

    if call.data == "fact:batch_sub":
        sel_files = sorted(data.get("fm_selected_files", []), key=_natural_sort_key)
        videos = [p for p in sel_files if Path(p).suffix.lower() in DownloaderService.VIDEO_EXTENSIONS]
        if not videos:
            return await call.answer("⚠️ هیچ فایل ویدئویی در بین فایل‌های انتخاب‌شده وجود ندارد!", show_alert=True)
        await state.update_data(target_videos=videos, fa_sub_path=None, en_sub_path=None, custom_output_dir=None)
        await state.set_state(SubtitleStates.waiting_manual_initial_mode)
        return await call.message.edit_text(
            f"✅ تعداد **`{len(videos)}` فایل ویدئویی** انتخاب شد.\n\n"
            "👇 **چه عملیاتی می‌خواهید روی این فایل‌ها انجام شود؟**",
            reply_markup=subtitle_mode_kb(),
            parse_mode="Markdown"
        )

    videos = [data["selected_video"]]
    if call.data == "vact:encode_ass":
        await state.update_data(target_videos=videos, operation_mode="encode_ass")
        return await _prompt_manual_encode_ass_qualities(call, state)

    mode_map = {
        "vact:softsub": "softsub",
        "vact:hardsub": "hardsub",
    }
    await state.update_data(
        target_videos=videos,
        operation_mode=mode_map[call.data],
        fa_sub_path=None,
        en_sub_path=None,
        custom_output_dir=None
    )
    await _prompt_fa_subtitle_step(call, state)
