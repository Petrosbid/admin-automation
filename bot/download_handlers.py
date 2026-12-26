import asyncio
import errno
import html
import logging
import math
import re
import shutil
import tempfile
import uuid
from weakref import WeakValueDictionary
from pathlib import Path
from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, FSInputFile, InlineKeyboardButton
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.utils.keyboard import InlineKeyboardBuilder

from services.download_archives import download_groups, download_parts, extract_downloads
from core.config_loader import cfg
from core.batch_rename import rename_files_to
from core.file_names import safe_basename
from core.queue_manager import (
    download_display_name,
    queue_engine,
    safe_throttled_edit_text,
    set_download_file_name,
    set_download_batch,
    set_download_work_dir,
)
from services.downloader_service import DownloaderService, is_edge_url, is_ipt_download
from services.eztv_tracker_service import eztv_tracker_service
from services.ipt_watch import parse_watch_query
from services.hairmova import HAIRMOVA_HOSTS, HairmovaError, is_hairmova_link, resolve_hairmova
from services.psa import PSAError, is_psa_link, resolve_psa
from services.subtitle_service import SubtitleService
from services.mkv_service import MKVService
from services.monitor_service import monitor_service
from services.monitor_subtitles import SubtitleAccessRequired, is_series_url
from services.nyaa_release import AUDIO_MISMATCH, audio_matches, episode_and_metadata
from services.automation_service import AutomationService
from services.cuteftp_service import CuteFTPService
from bot.rich_panel import RichPanel, code, location
from bot.keyboards import (
    smart_middle_truncate,
    BROWSER_PAGE_SIZE, main_menu_kb,
    download_folder_tree_browser_kb,
    extract_sub_entry_kb, local_extract_browser_kb
)

router = Router()
if "_HAIRMOVA_CHATS" not in globals():
    _HAIRMOVA_CHATS: set[int] = set()
if "_PSA_JOBS" not in globals():
    _PSA_JOBS: dict[int, tuple[str, asyncio.Task]] = {}
if "SERIES_REVIEWS" not in globals():
    SERIES_REVIEWS: dict[str, dict] = {}

# حافظه موقت برای نگهداری آیتم‌هایی که پس از اتمام دانلود منتظر تایید نام یا تصمیم FullHD توسط ادمین هستند
if "PENDING_POST_DL_ITEMS" not in globals():
    PENDING_POST_DL_ITEMS: dict[str, dict] = {}
if "PENDING_LINK_ACTIONS" not in globals():
    PENDING_LINK_ACTIONS: dict[str, dict] = {}
if "_ACTIVE_FULLHD_BATCH_MONITORS" not in globals():
    _ACTIVE_FULLHD_BATCH_MONITORS: set[asyncio.Task] = set()


class DownloadStates(StatesGroup):
    waiting_direct_link = State()
    waiting_private_torrent = State()
    waiting_private_watch = State()
    browsing_private_feed = State()
    waiting_remote_name = State()
    browsing_download_folder = State()
    waiting_new_dl_subfolder_name = State()
    waiting_link_for_sub_extract = State()
    browsing_local_for_sub_extract = State()
    waiting_post_dl_custom_name = State()
    waiting_series_pattern = State()


def is_admin(user_id: int) -> bool:
    return user_id in cfg.get("telegram", "admin_ids", [])


def _extract_batch_links(raw_text: str) -> list[str]:
    if not raw_text:
        return []
    for host in HAIRMOVA_HOSTS:
        raw_text = raw_text.replace(rf"https\://{host}/", f"https://{host}/")
    links: list[str] = []
    for line in raw_text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        # A pasted Markdown link may repeat the signed URL as its label.
        clean = re.sub(r"\[[^\]]*\]\((https?://(?i:edge)[^\s)]+)\)", r"\1", clean)
        matches = re.findall(r"(magnet:\?xt=[^\s]+|https?://[^\s]+)", clean)
        if matches:
            for m in matches:
                if is_edge_url(m):
                    m = m.replace(r"\&", "&").replace(r"\_", "_")
                if m not in links:
                    links.append(m)
        elif clean.startswith(("http://", "https://", "magnet:?")):
            if clean not in links:
                links.append(clean)
    return links


# ==============================================================================
# خط لوله هوشمند پس از دانلود (Post-Download Smart Pipeline)
# ==============================================================================

def _is_480p_download(dest_dir: Path, video_path: Path) -> bool:
    """Return True when the downloaded file belongs to a 480p quality folder/release."""
    candidates = [Path(dest_dir).name, Path(video_path).name]
    return any(
        bool(re.search(r"(?<!\d)480p(?!\d)", value, flags=re.IGNORECASE))
        for value in candidates
    )


def _rename_downloaded_video(video: Path, filename: str) -> Path:
    target = video.with_name(filename)
    if target == video:
        return video
    if target.exists():
        target = target.with_name(f"{target.stem}__{uuid.uuid4().hex[:6]}{target.suffix}")
    return video.rename(target)


def _resolve_series_or_movie_context(dest_dir: Path) -> tuple[bool, Path, str]:
    """
    تشخیص اینکه پوشه دانلود مربوط به فصل سریال است یا فیلم سینمایی:
    خروجی: (is_series, season_or_movie_root_dir, series_or_movie_title)
    """
    dest_dir = dest_dir.resolve()
    parts_low = [p.lower() for p in dest_dir.parts]

    movie_index = next((index for index, part in enumerate(parts_low) if part in ("movie", "movies")), None)
    if movie_index is not None:
        movie_root = Path(*dest_dir.parts[:movie_index + 2])
        return False, movie_root, movie_root.name

    if AutomationService.SEASON_DIR_REGEX.match(dest_dir.parent.name):
        season_dir = dest_dir.parent
        series_title = season_dir.parent.name
        return True, season_dir, series_title

    if AutomationService.SEASON_DIR_REGEX.match(dest_dir.name):
        season_dir = dest_dir
        series_title = season_dir.parent.name
        return True, season_dir, series_title

    is_ser = AutomationService.is_series_season_dir(dest_dir.parent)
    if is_ser:
        return True, dest_dir.parent, dest_dir.parent.name
    return False, dest_dir, dest_dir.name


async def _check_and_notify_missing_local_folders(bot: Bot, chat_id: int, season_or_movie_dir: Path):
    """
    بررسی پوشه‌های موجود روی سرور مقصد در مقایسه با پوشه‌های موجود در مبدا (Workspace):
    اگر روی سرور مقصد پوشه‌ای وجود دارد که در مبدا نیست، به کاربر در ربات اطلاع می‌دهد!
    """
    remote_season_path = AutomationService.compute_server_remote_dir_for_local_path(season_or_movie_dir)
    remote_info = await CuteFTPService.inspect_remote_dir(remote_season_path)
    if not remote_info.get("exists"):
        return

    server_dirs = set(remote_info.get("dirs", []))
    local_dirs = {d.name for d in season_or_movie_dir.iterdir() if d.is_dir()} if season_or_movie_dir.exists() else set()

    missing_locally = sorted([
        d for d in server_dirs
        if d not in local_dirs and d not in (".", "..")
    ])

    if missing_locally:
        token = uuid.uuid4().hex[:6]
        PENDING_POST_DL_ITEMS[token] = {
            "type": "sync_dirs",
            "local_base": str(season_or_movie_dir),
            "missing_dirs": missing_locally,
        }
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(
                text=f"📁 ساخت خودکار این {len(missing_locally)} پوشه در مبدا (Workspace)",
                callback_data=f"pdl:mkdirs:{token}"
            )
        )
        missing_str = "\n".join([f"• `{d}`" for d in missing_locally])
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"📡 **گزارش مغایرت پوشه‌های سرور مقصد و مبدا:**\n\n"
                f"در مسیر `{remote_season_path}` روی سرور اصلی، پوشه‌های زیر وجود دارند اما در پوشه مبدا (`{season_or_movie_dir.name}`) روی سیستم شما نیستند:\n"
                f"{missing_str}"
            ),
            reply_markup=kb.as_markup(),
            parse_mode="Markdown"
        )


async def _send_missing_remote_folder_upload_prompt(
    bot: Bot,
    chat_id: int,
    vid_path: Path,
    remote_folder_path: str,
    *,
    preserve_filename: bool = False,
):
    """وقتی بعد از دانلود می‌خواهد فایلی را آپلود کند اما پوشه‌اش روی سرور نیست، از کاربر سوال می‌پرسد"""
    token = uuid.uuid4().hex[:6]
    PENDING_POST_DL_ITEMS[token] = {
        "type": "missing_remote_folder",
        "vid_path": str(vid_path.resolve()),
        "remote_dir": remote_folder_path,
        "preserve_filename": preserve_filename,
    }
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"✅ بله، پوشه {vid_path.parent.name} در سرور ساخته و آپلود شود",
            callback_data=f"pdl:fhdyes:{token}"
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="❌ خیر، فقط در لوکال بماند (آپلود نشود)",
            callback_data=f"pdl:fhdno:{token}"
        )
    )
    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"❓ **پوشه مقصد روی سرور وجود ندارد!**\n\n"
            f"📄 فایل دانلودشده:\n`{vid_path.name}`\n"
            f"📂 پوشه محلی: `{vid_path.parent.name}`\n"
            f"☁️ مسیر سرور: `{remote_folder_path}`\n\n"
            "این پوشه در حال حاضر روی سرور مقصد وجود ندارد. آیا می‌خواهید پوشه ساخته شده و فایل آپلود شود؟"
        ),
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )

if "_english_download_locks" not in globals():
    _english_download_locks: WeakValueDictionary = WeakValueDictionary()


async def _extract_and_queue_fullhd_english_subtitle(
    bot: Bot,
    chat_id: int,
    video_path: Path,
    season_or_movie_dir: Path,
    is_series: bool,
    episode_tag: str,
    batch_id: str | None = None,
) -> Path | None:
    key = (Path(season_or_movie_dir).resolve(), episode_tag.upper() if is_series else "")
    lock = _english_download_locks.setdefault(key, asyncio.Lock())
    async with lock:
        return await _prepare_fullhd_english_subtitle(
            bot, chat_id, video_path, season_or_movie_dir, is_series, episode_tag, batch_id
        )


async def _prepare_fullhd_english_subtitle(
    bot: Bot,
    chat_id: int,
    video_path: Path,
    season_or_movie_dir: Path,
    is_series: bool,
    episode_tag: str,
    batch_id: str | None = None,
) -> Path | None:
    """
    Reuse an existing EN sidecar or extract one from the downloaded FullHD file.
    If that source has no English track, AutomationService checks the other local
    quality files for the same movie/episode before reporting that EN is missing.
    """
    video_path = Path(video_path).resolve()
    season_or_movie_dir = Path(season_or_movie_dir).resolve()
    if not video_path.is_file():
        return None

    try:
        plan = await AutomationService.analyze_and_build_plan(
            season_or_movie_dir,
            episode_tag if is_series and episode_tag else None,
        )
        if plan.category == "Anime":
            logging.info("Skipping separate EN subtitle extraction for Anime: %s", video_path.name)
            return None
        existing_en = AutomationService.find_existing_english_sidecar(plan)
        if existing_en:
            return existing_en
        existing_en = await AutomationService.extract_english_subtitle_for_plan(
            plan,
            preferred_video=video_path,
        )
    except Exception as exc:
        logging.exception("Could not extract English subtitle for %s", video_path)
        if batch_id:
            return None
        await bot.send_message(
            chat_id,
            "❌ <b>استخراج زیرنویس انگلیسی با خطا مواجه شد.</b>\n"
            f"📄 فایل FullHD: <code>{html.escape(video_path.name)}</code>\n"
            f"خطا: <code>{html.escape(str(exc)[:350])}</code>",
            parse_mode="HTML",
        )
        return None

    if not existing_en or not existing_en.is_file() or existing_en.stat().st_size <= 0:
        if batch_id:
            return None
        title = (
            season_or_movie_dir.parent.name
            if is_series and AutomationService.SEASON_DIR_REGEX.match(season_or_movie_dir.name)
            else season_or_movie_dir.name
        )
        item_label = f"{title} {episode_tag}".strip()
        await bot.send_message(
            chat_id,
            "⚠️ <b>زیرنویس انگلیسی پیدا نشد.</b>\n"
            f"🎬 عنوان: <code>{html.escape(item_label)}</code>\n"
            "فایل FullHD و تمام فایل‌های کیفیت موجود بررسی شدند، اما ترک انگلیسیِ متنی پیدا نشد.",
            parse_mode="HTML",
        )
        return None

    remote_dir = AutomationService.compute_server_remote_dir_for_local_path(existing_en)
    try:
        upload_task = await queue_engine.add_task(
            "upload",
            f"FullHD EN Subtitle [{remote_dir}]: {existing_en.name}",
            CuteFTPService.upload_path,
            existing_en,
            remote_dir,
            skip_identical=True,
            batch_id=batch_id,
            notify_completion=True,
        )
    except Exception as exc:
        logging.exception("Could not enqueue FullHD EN subtitle upload: %s", existing_en)
        await bot.send_message(
            chat_id,
            "⚠️ زیرنویس انگلیسی استخراج و ذخیره شد، اما صف آپلود آن ساخته نشد.\n"
            f"📄 فایل: <code>{html.escape(existing_en.name)}</code>\n"
            f"مقصد: <code>{html.escape(remote_dir)}</code>\n"
            f"خطا: <code>{html.escape(str(exc)[:250])}</code>",
            parse_mode="HTML",
        )
        return existing_en

    if batch_id:
        return existing_en
    await bot.send_message(
        chat_id,
        "🇬🇧 <b>زیرنویس انگلیسی آماده شد و آپلود آن در صف قرار گرفت.</b>\n"
        f"📄 فایل: <code>{html.escape(existing_en.name)}</code>\n"
        f"📂 پوشه محلی: <code>{html.escape(str(existing_en.parent))}</code>\n"
        f"☁️ مقصد FTP: <code>{html.escape(remote_dir)}</code>\n"
        f"🆔 تسک آپلود: <code>#{html.escape(upload_task.task_id)}</code>",
        parse_mode="HTML",
    )
    return existing_en


def _is_subtitle_output_dir(folder: Path) -> bool:
    name = folder.name.casefold()
    return name in ("softsub", "hardsub", "srt", "sub") or name.endswith(("-softsub", "-hardsub"))


def _skip_raw_movie_upload(video: Path, is_series: bool, root: Path) -> bool:
    if is_series or _is_subtitle_output_dir(video.parent):
        return False
    return bool(AutomationService.validated_local_fa_subtitles(root, root / "srt"))


async def _process_selected_fullhd_source(
    bot: Bot,
    chat_id: int,
    source_path: Path,
    season_or_movie_dir: Path,
    is_series: bool,
    episode_tag: str,
    automated_background: bool = False,
    source_already_handled: bool = False,
    *,
    preserve_filename: bool = False,
):
    source_path = Path(source_path).resolve()
    if not source_path.is_file():
        await bot.send_message(chat_id, "⚠️ فایل سورس FullHD انتخاب‌شده دیگر وجود ندارد.")
        return

    await _extract_and_queue_fullhd_english_subtitle(
        bot,
        chat_id,
        source_path,
        season_or_movie_dir,
        is_series,
        episode_tag,
    )
    await _schedule_fullhd_destination_automation(
        bot,
        chat_id,
        source_path,
        season_or_movie_dir,
        is_series,
        episode_tag,
        automated_background=automated_background,
    )
    if source_already_handled:
        return

    if _skip_raw_movie_upload(source_path, is_series, season_or_movie_dir):
        return await _check_and_prompt_auto_softsub_for_new_quality(
            bot, chat_id, source_path, is_series, season_or_movie_dir, episode_tag,
            automated_background=automated_background,
        )

    remote_dir = AutomationService.compute_server_remote_dir_for_local_path(source_path)
    try:
        remote_info = await CuteFTPService.inspect_remote_dir(remote_dir)
    except Exception:
        logging.exception("Could not inspect selected FullHD source upload destination %s", remote_dir)
        remote_info = {"exists": False}

    if bool(cfg.get("cuteftp", "auto_upload_after_download", True)) and remote_info.get("exists"):
        await queue_engine.add_task(
            "upload",
            f"AutoUpload FullHD Source [{remote_dir}]: {source_path.name}",
            CuteFTPService.upload_path,
            source_path,
            remote_dir,
            notify_completion=not automated_background,
            preserve_filename=preserve_filename,
        )
    elif not automated_background and not remote_info.get("exists"):
        await _send_missing_remote_folder_upload_prompt(
            bot,
            chat_id,
            source_path,
            remote_dir,
            preserve_filename=preserve_filename,
        )

    await _check_and_prompt_auto_softsub_for_new_quality(
        bot,
        chat_id,
        source_path,
        is_series,
        season_or_movie_dir,
        episode_tag,
        automated_background=automated_background,
    )


async def _register_named_movie_sources(
    bot: Bot, chat_id: int, movie_dir: Path, source_group: dict, source: Path,
):
    sources = source_group["paths"]
    sources.append(source)
    if len(sources) != source_group["count"]:
        return
    token = uuid.uuid4().hex[:8]
    PENDING_POST_DL_ITEMS[token] = {
        "type": "movie_fullhd_source_selection",
        "candidates": sources[:20],
        "movie_dir": movie_dir,
    }
    kb = InlineKeyboardBuilder()
    for idx, path in enumerate(sources[:20]):
        kb.row(InlineKeyboardButton(text=path.name[:60], callback_data=f"pdl:fhdsrc:{token}:{idx}"))
    await bot.send_message(
        chat_id, "🎬 نام فایل‌ها نهایی شد. سورس FullHD را برای انکود فیلم انتخاب کنید.",
        reply_markup=kb.as_markup(),
    )


async def _retry_video_transfer(operation, source: Path, target: Path) -> None:
    for delay in (0.5, 1, 2, 4, 4, 4, None):
        try:
            await asyncio.to_thread(operation, source, target)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (32, 33) or delay is None:
                raise
            logging.info("Video locked, retrying transfer in %ss: %s", delay, source)
            await asyncio.sleep(delay)


async def _publish_staged_video(source: Path, target: Path) -> None:
    # shutil.move falls back to copy + unlink even for a temporary sharing
    # violation. A failed unlink then reports failure after a successful copy.
    try:
        await _retry_video_transfer(Path.rename, source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise

    # Across volumes publish only a complete copy. Staging cleanup owns the original.
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        await _retry_video_transfer(shutil.copy2, source, temporary)
        await _retry_video_transfer(Path.rename, temporary, target)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logging.warning("Could not remove incomplete transfer: %s", temporary)
        raise


async def _smart_download_pipeline_job(
    bot: Bot,
    chat_id: int,
    target_link: str,
    dest_dir: Path,
    progress_callback=None,
    automated_background: bool = False,
    expected_episode_tag: str | None = None,
    anime_show: dict | None = None,
    telegram_file_id: str | None = None,
    defer_series_review: bool = False,
    private_torrent: bool = False,
    archive_links=None,
) -> list[Path]:
    """دانلود ایزوله، اکسترکت و اجرای پس‌پردازش فقط روی خروجی همین تسک."""
    dest_dir = Path(dest_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    # هر مجموعه پارت یا لینک مستقل پوشه staging خود را دارد؛ بنابراین تسک‌ها فایل‌های یکدیگر را نمی‌بینند.
    staging_dir = cfg.data_dir / "_incoming_downloads" / uuid.uuid4().hex[:12]
    staging_dir.mkdir(parents=True, exist_ok=True)
    set_download_work_dir(staging_dir)
    new_videos: list[Path] = []
    failed_transfer = None

    try:
        if telegram_file_id:
            await bot.download(telegram_file_id, destination=staging_dir / Path(target_link).name)
        elif archive_links:
            await download_parts(archive_links, staging_dir, DownloaderService.download, progress_callback)
        else:
            await DownloaderService.download(
                target_link,
                staging_dir,
                progress_callback=progress_callback,
                private_torrent=private_torrent,
            )

        await asyncio.to_thread(extract_downloads, staging_dir, progress_callback)
        staged_candidates = staging_dir.rglob("*")
        staged_videos = sorted(
            {
                p.resolve()
                for p in staged_candidates
                if p.exists()
                and p.is_file()
                and p.suffix.lower() in DownloaderService.VIDEO_EXTENSIONS
            },
            key=lambda p: p.as_posix().casefold(),
        )
        if not staged_videos:
            raise FileNotFoundError(
                "این تسک هیچ فایل ویدئویی دانلود نکرد؛ خروجی تسک‌های دیگر به‌عنوان نتیجه استفاده نشد."
            )

        if automated_background and expected_episode_tag:
            fallback_season = AutomationService.extract_season_num_from_dir(dest_dir)
            if anime_show:
                matches = [episode_and_metadata(item.name, anime_show) for item in staged_videos]
                found_tags = [
                    f"S{anime_show['season']:02d}E{match[0]:02d}" if match else None
                    for match in matches
                ]
            else:
                found_tags = [
                    AutomationService.extract_episode_tag(item.name, fallback_season=fallback_season)
                    for item in staged_videos
                ]
            is_ambiguous = len(staged_videos) != 1
            has_multi_episode_name = any(
                re.search(
                    r"(?i)\bS\d{1,2}E\d{1,3}(?:[-+._ &]+E?\d{1,3}|E\d{1,3})\b",
                    item.name,
                )
                for item in staged_videos
            )
            has_wrong_episode = any(
                not tag or tag.upper() != expected_episode_tag.upper()
                for tag in found_tags
            )
            reason = ""
            if is_ambiguous:
                reason = "تورنت بیش از یک فایل ویدئویی تحویل داد"
            elif has_multi_episode_name:
                reason = "نام فایل نشان‌دهنده بسته چندقسمتی است"
            elif has_wrong_episode:
                reason = f"نام فایل با قسمت مورد انتظار {expected_episode_tag} مغایرت داشت"
            elif anime_show:
                info = await MKVService.inspect_tracks(staged_videos[0])
                if not audio_matches(info.get("tracks", []), anime_show["dual_audio"]):
                    reason = AUDIO_MISMATCH

            if reason:
                quarantine_dir = cfg.data_dir / "_rejected_downloads" / uuid.uuid4().hex[:10]
                quarantine_dir.mkdir(parents=True, exist_ok=True)
                for item in staged_videos:
                    if item.exists():
                        failed_transfer = item
                        await _publish_staged_video(item, quarantine_dir / item.name)
                        failed_transfer = None
                raise RuntimeError(
                    f"{reason}. "
                    f"فایل‌ها برای بررسی در {quarantine_dir} نگه داشته شدند."
                )

        is_series, season_or_movie_dir, series_or_movie_title = _resolve_series_or_movie_context(dest_dir)
        raw_quality = (
            is_series and dest_dir.parent == season_or_movie_dir
            and (AutomationService.QUALITY_TAG.search(dest_dir.name) or "fullhd" in dest_dir.name.casefold())
            and not re.search(r"(?:soft|hard)[-_. ]?sub", dest_dir.name, re.I)
        )
        for source_video in staged_videos:
            if raw_quality:
                failed_transfer = source_video
                try:
                    await MKVService.clean_raw_episode(source_video, progress_callback)
                except Exception as exc:
                    raise RuntimeError(
                        f"پاک‌سازی فایل خام ناموفق بود. فایل اصلی در {source_video} نگه داشته شد. {exc}"
                    ) from exc
                failed_transfer = None
            target_video = dest_dir / source_video.name
            if target_video.exists():
                try:
                    if target_video.stat().st_size == source_video.stat().st_size:
                        logging.info("Duplicate download skipped: %s", target_video)
                        if not automated_background:
                            eztv_tracker_service.record_manual_video(target_video)
                        continue
                except OSError:
                    pass
                target_video = dest_dir / (
                    f"{source_video.stem}__{uuid.uuid4().hex[:6]}{source_video.suffix}"
                )

            failed_transfer = source_video
            await _publish_staged_video(source_video, target_video)
            failed_transfer = None
            new_videos.append(target_video.resolve())
            if not automated_background:
                eztv_tracker_service.record_manual_video(target_video)
            try:
                quality_folder = dest_dir.name
                is_quality_folder = bool(
                    re.search(
                        r"(?i)(?<!\d)(?:2160p|1080p|720p|480p|360p|240p|fullhd)(?!\d)",
                        quality_folder,
                    )
                )
                from services.daily_activity_service import DailyActivityService
                DailyActivityService.record_media_file(
                    "quality_added" if is_quality_folder else "download_completed",
                    target_video,
                    source="IPTorrents" if is_ipt_download(target_link) else (
                        "Nyaa" if anime_show else "EZTV" if automated_background else "Manual"
                    ),
                    quality_folder=quality_folder,
                )
            except Exception:
                logging.exception("Could not record downloaded media file")

    except OSError as exc:
        if failed_transfer is None:
            raise
        raise RuntimeError(
            f"دانلود کامل شد اما انتقال ناموفق بود. پوشهٔ فایل: {staging_dir} — {exc}"
        ) from exc
    finally:
        set_download_work_dir(None)
        if failed_transfer is None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        else:
            set_download_file_name(failed_transfer.name)

    if not new_videos:
        logging.info("Download contained no new video files in %s", dest_dir)
        return []

    set_download_file_name(", ".join(path.name for path in new_videos))
    if is_series and not automated_background and (defer_series_review or len(new_videos) > 1):
        for index, video in enumerate(new_videos):
            if _is_480p_download(dest_dir, video):
                new_videos[index] = await MKVService.convert_eac3_audio_to_aac(
                    video, progress_callback=progress_callback,
                )
        if not defer_series_review:
            # One archive or torrent can itself contain a complete season.
            batch_id = "series-" + uuid.uuid4().hex[:10]
            set_download_batch(batch_id)
            await _prepare_series_review(bot, chat_id, batch_id, new_videos)
        return new_videos

    # همگام‌سازی ساختار فصل با سرور؛ در دانلود برنامه‌ریزی‌شده پیام جداگانه صادر نمی‌کنیم.
    if not automated_background:
        try:
            await _check_and_notify_missing_local_folders(bot, chat_id, season_or_movie_dir)
        except Exception:
            logging.exception("Could not compare remote and local season folders")

    remote_folder_path = AutomationService.compute_server_remote_dir_for_local_path(dest_dir)
    try:
        remote_folder_info = await CuteFTPService.inspect_remote_dir(remote_folder_path)
    except Exception as exc:
        logging.warning("Could not inspect remote download folder %s: %s", remote_folder_path, exc)
        remote_folder_info = {"files": [], "exists": False}

    server_files_in_folder = remote_folder_info.get("files", [])
    remote_folder_exists = bool(remote_folder_info.get("exists", False))
    auto_upload_cfg = bool(cfg.get("cuteftp", "auto_upload_after_download", True))
    movie_qualities = {}
    fullhd_candidates = []
    movie_source_group = None
    if not is_series:
        movie_qualities = {
            video: await AutomationService.detect_movie_quality(video, dest_dir.name)
            for video in new_videos
        }
        fullhd_candidates = AutomationService.find_fullhd_source_candidates([
            video for video, quality in movie_qualities.items() if quality == "1080p"
        ])
        if len(fullhd_candidates) > 1:
            movie_source_group = {"count": len(fullhd_candidates), "paths": []}

    for index, vid in enumerate(new_videos):
        set_download_file_name(vid.name)
        movie_quality = movie_qualities.get(vid)
        is_fullhd_source = (
            dest_dir.name.casefold() == "fullhd" if is_series
            else vid in fullhd_candidates and movie_source_group is None
        )
        source_group = movie_source_group if vid in fullhd_candidates else None
        if _is_480p_download(dest_dir, vid):
            if progress_callback:
                progress_callback("در حال بررسی کدک صدا در فایل 480p...")
            vid = await MKVService.convert_eac3_audio_to_aac(
                vid,
                progress_callback=progress_callback,
            )

        ep_tag = AutomationService.extract_episode_tag(
            vid.name,
            fallback_season=AutomationService.extract_season_num_from_dir(season_or_movie_dir),
        ) or ""
        if automated_background and expected_episode_tag:
            ep_tag = expected_episode_tag

        if is_series and is_fullhd_source:
            if ep_tag and server_files_in_folder:
                copied_fullhd_name = AutomationService.match_filename_from_server_siblings(
                    server_files_in_folder, ep_tag, vid.suffix, dest_dir.name,
                )
                if copied_fullhd_name:
                    vid = _rename_downloaded_video(vid, copied_fullhd_name)
                    new_videos[index] = vid
                    set_download_file_name(vid.name)

            await _process_selected_fullhd_source(
                bot,
                chat_id,
                vid,
                season_or_movie_dir,
                is_series,
                ep_tag,
                automated_background=automated_background,
            )
            continue

        ask_missing_folder_question = not remote_folder_exists
        should_auto_upload = auto_upload_cfg and remote_folder_exists

        copied_server_name = None
        if is_series and ep_tag and server_files_in_folder:
            copied_server_name = AutomationService.match_filename_from_server_siblings(
                server_files_in_folder, ep_tag, vid.suffix, dest_dir.name,
            )

        if copied_server_name:
            vid = _rename_downloaded_video(vid, copied_server_name)
            new_videos[index] = vid
            set_download_file_name(vid.name)

            if ask_missing_folder_question and not automated_background:
                await _send_missing_remote_folder_upload_prompt(
                    bot, chat_id, vid, remote_folder_path
                )
            elif should_auto_upload:
                await queue_engine.add_task(
                    "upload",
                    f"AutoUpload [{remote_folder_path}]: {vid.name}",
                    CuteFTPService.upload_path,
                    vid,
                    remote_folder_path,
                )

            await _check_and_prompt_auto_softsub_for_new_quality(
                bot=bot,
                chat_id=chat_id,
                vid_path=vid,
                is_series=is_series,
                season_or_movie_dir=season_or_movie_dir,
                ep_tag=ep_tag,
                automated_background=automated_background,
            )
        else:
            suggested_std_name = vid.name
            if not (automated_background and is_series):
                suggested_std_name = await AutomationService.build_standard_raw_filename_for_folder(
                    video_path=vid,
                    folder_name=dest_dir.name,
                    series_or_movie_title=series_or_movie_title,
                    season_ep_tag=ep_tag,
                    is_series=is_series,
                    movie_quality=movie_quality,
                )
            if automated_background:
                vid = _rename_downloaded_video(vid, suggested_std_name)
                new_videos[index] = vid
                set_download_file_name(vid.name)
                if is_fullhd_source:
                    await _process_selected_fullhd_source(
                        bot, chat_id, vid, season_or_movie_dir, is_series, ep_tag,
                        automated_background=True,
                    )
                    continue
                if should_auto_upload and not _skip_raw_movie_upload(vid, is_series, season_or_movie_dir):
                    await queue_engine.add_task(
                        "upload",
                        f"AutoUpload [{remote_folder_path}]: {vid.name}",
                        CuteFTPService.upload_path,
                        vid,
                        remote_folder_path,
                        notify_completion=False,
                    )
                if source_group:
                    await _register_named_movie_sources(bot, chat_id, season_or_movie_dir, source_group, vid)
                await _check_and_prompt_auto_softsub_for_new_quality(
                    bot=bot,
                    chat_id=chat_id,
                    vid_path=vid,
                    is_series=is_series,
                    season_or_movie_dir=season_or_movie_dir,
                    ep_tag=ep_tag,
                    automated_background=True,
                )
            else:
                await _send_standard_name_confirmation_prompt(
                    bot=bot,
                    chat_id=chat_id,
                    vid_path=vid,
                    suggested_name=suggested_std_name,
                    remote_folder_path=remote_folder_path,
                    should_auto_upload=should_auto_upload,
                    ask_fullhd_e01_question=ask_missing_folder_question,
                    fullhd_auto_encode=is_fullhd_source,
                    episode_tag=ep_tag,
                    movie_source_group=source_group,
                )

    set_download_file_name(", ".join(path.name for path in new_videos))
    return new_videos


async def _send_fullhd_e01_prompt(bot: Bot, chat_id: int, vid_path: Path, remote_folder_path: str):
    # سازگاری با callbackهای قدیمی؛ سوال اکنون برای هر پوشه مقصدی استفاده می‌شود.
    return await _send_missing_remote_folder_upload_prompt(
        bot, chat_id, vid_path, remote_folder_path
    )

def _release_fullhd_monitor(task: asyncio.Task):
    _ACTIVE_FULLHD_BATCH_MONITORS.discard(task)
    if task.cancelled():
        return
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error:
        logging.error(
            "Batch status monitor failed: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


def _fullhd_status_markup():
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📊 مشاهده صف کامل", callback_data="menu:queues"),
        InlineKeyboardButton(text="📂 فایل‌منیجر", callback_data="menu:file_mgr"),
    )
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))
    return kb.as_markup()


def _build_fullhd_status_text(title: str, tasks: list, notes: list[str], final: bool = False) -> str:
    running = [
        t for t in tasks
        if not t.is_finished and ("اجرا" in str(t.status) or t.running_asyncio_task is not None)
    ]
    done = [
        t for t in tasks
        if t.is_finished and "خطا" not in str(t.status) and "لغو" not in str(t.status)
    ]
    failed = [t for t in tasks if "خطا" in str(t.status) or "لغو" in str(t.status)]
    pending = [t for t in tasks if not t.is_finished and t not in running]

    if final:
        stage = "✅ تمام عملیات ثبت‌شده پایان یافت"
    elif any(t.queue_type == "upload" for t in running):
        stage = "☁️ آپلود خروجی‌ها به سرور"
    elif any(t.queue_type == "mkvtoolnix" for t in running):
        stage = "📎 ساخت نسخه SoftSub"
    elif any(t.queue_type == "handbrake" for t in running):
        stage = "🎬 انکود کیفیت‌های EBTV"
    elif pending:
        stage = "⏳ انتظار در صف پردازش"
    else:
        stage = "🧾 آماده‌سازی گزارش"

    lines = [
        f"🎬 <b>اتوماسیون FullHD: {html.escape(title)}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📍 <b>{stage}</b>",
        (
            f"✅ تکمیل‌شده: <b>{len(done)}</b>  |  "
            f"⚙️ در حال اجرا: <b>{len(running)}</b>  |  "
            f"⏳ منتظر: <b>{len(pending)}</b>"
        ),
        f"❌ خطا/لغو: <b>{len(failed)}</b>",
        "",
        "<b>عملیات:</b>",
    ]

    for task in tasks[:14]:
        if "خطا" in str(task.status):
            icon, detail = "❌", str(task.error or task.progress or "خطا")[:70]
        elif "لغو" in str(task.status):
            icon, detail = "🛑", "لغو شد"
        elif task.is_finished:
            icon, detail = "✅", "تکمیل شد"
        elif task in running:
            icon, detail = "⚙️", str(task.progress or "در حال اجرا")[:70]
        else:
            icon, detail = "⏳", "در انتظار"
        lines.append(
            f"{icon} <code>#{html.escape(str(task.task_id))} "
            f"{html.escape(str(task.title)[:85])}</code> — "
            f"<i>{html.escape(detail)}</i>"
        )

    if len(tasks) > 14:
        lines.append(f"<i>... و {len(tasks) - 14} عملیات دیگر</i>")

    if notes:
        lines.extend(["", "<b>یادداشت‌ها:</b>"])
        lines.extend(f"▫️ {html.escape(note[:160])}" for note in notes[:6])

    if final and failed:
        lines.extend(["", "⚠️ <b>اتوماسیون پایان یافت، اما بخشی از عملیات خطا یا لغو شد.</b>"])
    elif final:
        lines.extend(["", "🎉 <b>اتوماسیون با موفقیت به پایان رسید.</b>"])
    return "\n".join(lines)[:3900]


async def _watch_fullhd_batch(
    status_message: Message,
    batch_id: str,
    title: str,
    initial_tasks: list,
    notes: list[str],
):
    known = {task.task_id: task for task in initial_tasks}
    markup = _fullhd_status_markup()
    # The initial Telegram message already contains this text; avoid an immediate duplicate edit.
    last_text = _build_fullhd_status_text(title, list(known.values()), notes)
    stable_cycles = 0

    while True:
        # زیرتسک‌های Upload که پس از Encode یا SoftSub به صف اضافه می‌شوند، batch را به ارث می‌برند.
        for task in list(queue_engine.tasks.values()):
            if getattr(task, "batch_id", None) == batch_id:
                known[task.task_id] = task

        tasks = list(known.values())
        complete = bool(tasks) and all(task.is_finished for task in tasks)
        stable_cycles = stable_cycles + 1 if complete else 0
        report = _build_fullhd_status_text(
            title, tasks, notes, final=stable_cycles >= 2
        )
        if report != last_text:
            updated = await safe_throttled_edit_text(
                status_message,
                report,
                min_interval_sec=8.0,
                reply_markup=markup,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            if updated:
                last_text = report

        if stable_cycles >= 2:
            return
        await asyncio.sleep(3)


async def _watch_fullhd_batch_notification(
    bot: Bot,
    chat_id: int,
    batch_id: str,
    title: str,
    initial_tasks: list,
    notes: list[str],
):
    """Send one final report after all workers and their child uploads finish."""
    known = {task.task_id: task for task in initial_tasks}
    stable_cycles = 0

    while True:
        # Include uploads queued by encode workers; batch_id is inherited from
        # QueueManager's automation context variables.
        for task in list(queue_engine.tasks.values()):
            if getattr(task, "batch_id", None) == batch_id:
                known[task.task_id] = task

        tasks = list(known.values())
        complete = bool(tasks) and all(task.is_finished for task in tasks)
        stable_cycles = stable_cycles + 1 if complete else 0
        if stable_cycles >= 2:
            if batch_id.startswith("series-"):
                done = sum(not t.error and not t.is_cancelled for t in tasks)
                final_report = (
                    f"📦 پایان پردازش دستهٔ <b>{html.escape(title)}</b> · <code>{batch_id}</code>\n"
                    f"✅ موفق {done} · خطا یا لغو {len(tasks) - done}"
                )
            else:
                final_report = _build_fullhd_status_text(title, tasks, notes, final=True)
            try:
                await bot.send_message(
                    chat_id,
                    final_report,
                    reply_markup=_fullhd_status_markup(),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Exception:
                logging.exception(
                    "Could not send completion notification for batch %s",
                    batch_id,
                )
            return

        await asyncio.sleep(3)


async def _run_fullhd_encode_with_destination_routing(
    encode_target,
    fa_sub: Path | None,
    en_sub: Path | None,
    brand: str,
    remote_ebtv_dir: str | None,
    local_softsub_dir: Path | None,
    remote_softsub_dir: str | None,
    progress_callback=None,
) -> Path:
    """انکود FullHD؛ در صورت وجود مقصد SoftSub و زیرنویس، Mux وگرنه آپلود EBTV."""
    encoded = await AutomationService.run_hardsub_or_encode_and_optional_upload(
        encode_target,
        fa_sub,
        en_sub,
        brand,
        False,
        progress_callback,
    )

    if remote_softsub_dir and local_softsub_dir and fa_sub and fa_sub.exists():
        soft_file = local_softsub_dir / AutomationService.build_softsub_filename(encoded)
        await AutomationService.run_softsub_and_optional_upload(
            encoded,
            soft_file,
            fa_sub,
            en_sub,
            brand,
            True,
            progress_callback,
        )
    elif remote_ebtv_dir:
        await queue_engine.add_task(
            "upload",
            f"AutoUpload FullHD Encode [{remote_ebtv_dir}]: {encoded.name}",
            CuteFTPService.upload_path,
            encoded,
            remote_ebtv_dir,
        )
    elif remote_softsub_dir:
        # فایل خام encode شده نباید در پوشه‌ای بارگذاری شود که مخصوص خروجی SoftSub است.
        logging.warning(
            "SoftSub destination %s exists but no matching Persian subtitle was found; "
            "keeping encoded file locally instead of uploading a non-SoftSub file there.",
            remote_softsub_dir,
        )
    return encoded


async def _schedule_fullhd_destination_automation(
    bot: Bot,
    chat_id: int,
    vid_path: Path,
    season_or_movie_dir: Path,
    is_series: bool,
    ep_tag: str,
    automated_background: bool = False,
    series_batch_id: str | None = None,
):
    """
    کیفیت‌های تعریف‌شده در مقصد را می‌خواند و فقط همان رزولوشن‌ها را از FullHD انکود می‌کند.
    وجود پوشه -SoftSub به معنی ساخت نسخه SoftSub در همان مقصد است؛ در غیر این صورت
    فایل انکودشده به پوشه EBTV متناظر Upload می‌شود.
    """
    if not vid_path.exists():
        return

    remote_root = AutomationService.compute_server_remote_dir_for_local_path(season_or_movie_dir)
    try:
        remote_info = await CuteFTPService.inspect_remote_dir(remote_root)
    except Exception as exc:
        if automated_background:
            logging.warning("FullHD quality inspection failed for %s: %s", remote_root, exc)
            return
        await bot.send_message(
            chat_id,
            f"⚠️ بررسی پوشه‌های کیفیت مقصد ناموفق بود؛ انکود خودکار انجام نشد.\n"
            f"مسیر: <code>{html.escape(remote_root)}</code>\n"
            f"خطا: <code>{html.escape(str(exc)[:250])}</code>",
            parse_mode="HTML",
        )
        return

    if not remote_info.get("exists"):
        if automated_background:
            logging.info("FullHD destination is not present remotely: %s", remote_root)
            return
        await bot.send_message(
            chat_id,
            f"⚠️ پوشه مقصد قابل بررسی نیست یا دسترسی FTP تنظیم نشده است؛ "
            f"کیفیت‌های EBTV برای <code>{html.escape(remote_root)}</code> شناسایی نشدند.",
            parse_mode="HTML",
        )
        return

    quality_map: dict[str, dict[str, str]] = {}
    for remote_name in remote_info.get("dirs", []):
        name = str(remote_name).strip()
        low = name.casefold()
        match = re.search(r"(?i)(1080p|720p|480p)", name)
        if not match:
            continue
        q_tag = match.group(1).lower()
        if not (
            re.search(r"(?i)(?:^|[-._\s])EBTV$", name)
            or re.search(r"(?i)(?:^|[-._\s])EBTV-SoftSub$", name)
        ):
            continue

        bucket = quality_map.setdefault(q_tag, {})
        if re.search(r"(?i)(?:^|[-._\s])EBTV-SoftSub$", name):
            bucket["soft"] = name
        else:
            bucket["base"] = name

    if not quality_map:
        if automated_background:
            logging.info("No remote EBTV quality folders found for FullHD source %s", vid_path)
            return
        await bot.send_message(
            chat_id,
            f"ℹ️ در مسیر <code>{html.escape(remote_root)}</code> هیچ پوشه‌ای با پسوند "
            "<code>EBTV</code> یا <code>EBTV-SoftSub</code> پیدا نشد؛ "
            "فایل FullHD در Workspace باقی ماند.",
            parse_mode="HTML",
        )
        return

    if not AutomationService.get_movie_ass_logo_path().exists():
        if automated_background:
            logging.warning("movie.ass is missing; skipping FullHD encode for %s", vid_path)
            return
        await bot.send_message(
            chat_id,
            "❌ فایل <code>movie.ass</code> برای انکود/واترمارک در مسیر presets یا کنار برنامه پیدا نشد؛ "
            "انکود خودکار انجام نشد.",
            parse_mode="HTML",
        )
        return

    plan = await AutomationService.analyze_and_build_plan(
        season_or_movie_dir,
        ep_tag if is_series and ep_tag else None,
    )
    fa_sub = None
    en_sub = AutomationService.find_existing_english_sidecar(plan) if plan.category != "Anime" else None
    try:
        candidates = AutomationService.find_local_fa_subtitles(plan)
        key = plan.season_ep_tag if (plan.is_series and plan.season_ep_tag) else "MOVIE"
        matched = AutomationService.match_subtitles_to_episodes([plan], candidates)
        candidate = matched.get(key)
        if candidate and candidate.exists():
            fa_sub = candidate
    except Exception as exc:
        logging.warning("Could not match FullHD subtitle: %s", exc)

    qualities = sorted(
        quality_map,
        key=lambda q: {"1080p": 1, "720p": 2, "480p": 3}.get(q, 9),
    )
    targets = AutomationService.build_manual_encode_ass_targets([vid_path], qualities)
    if not is_series:
        source_type = AutomationService.detect_source_type(vid_path.name)
        for target in targets:
            movie_output_name = AutomationService.build_encode_ass_filename(
                season_or_movie_dir.name,
                "",
                target.quality_tag,
                source_type,
            )
            target.output_file = target.output_file.with_name(movie_output_name)
    targets_by_quality = {target.quality_tag: target for target in targets}
    batch_id = series_batch_id or uuid.uuid4().hex[:10]
    tasks = []
    notes: list[str] = []

    for q_tag in qualities:
        target = targets_by_quality.get(q_tag)
        if not target:
            notes.append(f"{q_tag}: preset انکود متناظر ساخته نشد.")
            continue

        names = quality_map[q_tag]
        base_name = names.get("base", f"{q_tag}-EBTV")
        soft_name = names.get("soft")

        local_encode_dir = season_or_movie_dir / base_name
        local_encode_dir.mkdir(parents=True, exist_ok=True)
        target.output_dir = local_encode_dir
        target.output_file = local_encode_dir / target.output_file.name

        local_soft_dir = (season_or_movie_dir / soft_name) if soft_name else None
        if local_soft_dir:
            local_soft_dir.mkdir(parents=True, exist_ok=True)

        remote_base = None
        if "base" in names and (is_series or not fa_sub):
            remote_base = f"{remote_root.rstrip('/')}/{base_name}"
        remote_soft = f"{remote_root.rstrip('/')}/{soft_name}" if soft_name else None

        if soft_name and (not fa_sub or not fa_sub.exists()):
            notes.append(
                f"{q_tag}: پوشه SoftSub مقصد وجود دارد اما زیرنویس فارسی این عنوان/قسمت پیدا نشد؛ "
                "در صورت وجود پوشه EBTV اصلی، خروجی انکودشده به آن ارسال می‌شود."
            )

        task = await queue_engine.add_task(
            "handbrake",
            f"FullHD Encode [{q_tag}]: {target.output_file.name}",
            _run_fullhd_encode_with_destination_routing,
            target,
            fa_sub,
            en_sub,
            cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::."),
            remote_base,
            local_soft_dir,
            remote_soft,
            batch_id=batch_id,
            notify_completion=False,
        )
        tasks.append(task)

    if series_batch_id:
        return len(tasks)
    if not tasks:
        if automated_background:
            logging.warning("No FullHD encode tasks could be scheduled for %s: %s", vid_path, notes)
            return
        return await bot.send_message(
            chat_id,
            "⚠️ کیفیت مناسب برای انکود در صف قرار نگرفت.",
            parse_mode="HTML",
        )

    status_title = (
        season_or_movie_dir.parent.name
        if is_series and AutomationService.SEASON_DIR_REGEX.match(season_or_movie_dir.name)
        else season_or_movie_dir.name
    )

    if automated_background:
        logging.info(
            "Scheduled %d FullHD encode tasks for %s: %s",
            len(tasks),
            vid_path.name,
            [task.task_id for task in tasks],
        )
        monitor = asyncio.create_task(
            _watch_fullhd_batch_notification(
                bot, chat_id, batch_id, status_title, tasks, notes
            ),
            name=f"fullhd-notify-{batch_id}",
        )
        _ACTIVE_FULLHD_BATCH_MONITORS.add(monitor)
        monitor.add_done_callback(_release_fullhd_monitor)
        return
    status_message = await bot.send_message(
        chat_id,
        _build_fullhd_status_text(status_title, tasks, notes),
        reply_markup=_fullhd_status_markup(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    monitor = asyncio.create_task(
        _watch_fullhd_batch(status_message, batch_id, status_title, tasks, notes),
        name=f"fullhd-status-{batch_id}",
    )
    _ACTIVE_FULLHD_BATCH_MONITORS.add(monitor)
    monitor.add_done_callback(_release_fullhd_monitor)


async def _softsub_info(vid_path: Path, is_series: bool, season_or_movie_dir: Path, ep_tag: str):
    if not vid_path.exists():
        return

    # اگر خودِ پوشه از نوع SoftSub یا HardSub است، نیازی به سافت‌ساب مجدد نیست
    if _is_subtitle_output_dir(vid_path.parent):
        return

    plan = await AutomationService.analyze_and_build_plan(
        season_or_movie_dir,
        ep_tag if is_series else None
    )

    # جستجوی دقیق زیرنویس فارسی مربوط به همین قسمت در پوشه srt/FA یا srt
    fa_candidates = AutomationService.find_local_fa_subtitles(plan)
    matched_map = AutomationService.match_subtitles_to_episodes([plan], fa_candidates)
    key = plan.season_ep_tag if (is_series and plan.season_ep_tag) else "MOVIE"
    fa_sub = matched_map.get(key)
    remote_sub = None
    if not fa_sub or not fa_sub.exists():
        fa_sub = None
        remote_sub = await AutomationService.find_remote_fa_subtitle(plan)
        if not remote_sub:
            return

    en_sub = AutomationService.find_existing_english_sidecar(plan) if plan.category != "Anime" else None

    if is_series and vid_path.parent.resolve() != season_or_movie_dir.resolve():
        soft_out_dir = season_or_movie_dir / f"{vid_path.parent.name}-SoftSub"
    else:
        soft_out_dir = season_or_movie_dir / "SoftSub"

    soft_name = AutomationService.build_softsub_filename(vid_path, preserve_name=True)
    soft_out_file = soft_out_dir / soft_name
    remote_soft_dir = AutomationService.compute_server_remote_dir_for_local_path(soft_out_dir)

    return {
        "type": "new_quality_softsub",
        "raw_video": str(vid_path.resolve()),
        "output_file": str(soft_out_file.resolve()),
        "fa_sub": str(fa_sub.resolve()) if fa_sub else None,
        "remote_sub": remote_sub,
        "en_sub": str(en_sub.resolve()) if en_sub else None,
        "quality_folder": vid_path.parent.name,
        "remote_soft_dir": remote_soft_dir,
    }


async def _check_and_prompt_auto_softsub_for_new_quality(
    bot: Bot,
    chat_id: int,
    vid_path: Path,
    is_series: bool,
    season_or_movie_dir: Path,
    ep_tag: str,
    automated_background: bool = False
):
    """
    بررسی وجود زیرنویس فارسی در پوشه زیرنویس پس از دانلود یک کیفیت جدید:
    اگر برای این قسمت (یا فیلم) زیرنویس فارسی موجود باشد، از کاربر تاییدیه می‌گیرد
    تا نسخه سافت‌ساب این کیفیت جدید را هم بسازد و به سرور آپلود کند.
    """
    info = await _softsub_info(vid_path, is_series, season_or_movie_dir, ep_tag)
    if not info:
        return
    soft_out_file = Path(info["output_file"])
    soft_out_dir = soft_out_file.parent
    remote_soft_dir = info["remote_soft_dir"]
    remote_sub = info["remote_sub"]
    fa_sub = Path(info["fa_sub"]) if info["fa_sub"] else None
    en_sub = Path(info["en_sub"]) if info["en_sub"] else None
    if automated_background and fa_sub:
        brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")
        auto_upload = False
        if bool(cfg.get("cuteftp", "auto_upload_after_download", True)):
            try:
                remote_info = await CuteFTPService.inspect_remote_dir(remote_soft_dir)
                auto_upload = bool(remote_info.get("exists", False))
            except Exception:
                logging.exception("Could not inspect automatic SoftSub destination %s", remote_soft_dir)

        task = await queue_engine.add_task(
            "mkvtoolnix",
            f"AutoSoftSub [{vid_path.parent.name}]: {soft_out_file.name}",
            AutomationService.run_softsub_and_optional_upload,
            vid_path,
            soft_out_file,
            fa_sub,
            en_sub,
            brand,
            auto_upload,
            notify_completion=False,
        )
        logging.info(
            "Automatic SoftSub queued for %s (task=%s, upload=%s)",
            vid_path.name,
            task.task_id,
            auto_upload,
        )
        return

    token = uuid.uuid4().hex[:6]
    PENDING_POST_DL_ITEMS[token] = info

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="✅ بله، سافت‌ساب کن و در سرور آپلود کن",
            callback_data=f"pdl:softyes:{token}"
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="📎 فقط سافت‌ساب کن (بدون آپلود)",
            callback_data=f"pdl:softlocal:{token}"
        ),
        InlineKeyboardButton(
            text="❌ خیر، نیازی نیست",
            callback_data=f"pdl:softno:{token}"
        )
    )

    en_badge = f"`{en_sub.name}`" if en_sub else "`داخلی فیلم / ندارد`"
    fa_label = f"`{fa_sub.name}`" if fa_sub else f"`{remote_sub['filename']}` روی سرور {remote_sub['server_name']}"
    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"🎬 **زیرنویس فارسی برای این کیفیت جدید پیدا شد!**\n\n"
            f"📥 **کیفیت دانلودشده:** `{vid_path.parent.name}/{vid_path.name}`\n"
            f"🇮🇷 **زیرنویس فارسی یافت‌شده:** {fa_label}\n"
            f"🇬🇧 **زیرنویس انگلیسی:** {en_badge}\n"
            f"📂 **مسیر سافت‌ساب خروجی:** `{soft_out_dir.name}/{soft_out_file.name}`\n"
            f"☁️ **مسیر آپلود در سرور:** `{remote_soft_dir}`\n\n"
            "آیا می‌خواهید این کیفیت جدید به صورت خودکار **سافت‌ساب شده و به سرور آپلود گردد**؟"
        ),
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


async def _run_softsub_with_remote_subtitle(
    raw_video: Path, output_file: Path, remote_sub: dict, en_sub: Path | None,
    brand: str, auto_upload: bool, progress_callback=None,
) -> Path:
    if progress_callback:
        progress_callback("در حال دریافت زیرنویس فارسی از سرور...")
    with tempfile.TemporaryDirectory(prefix="ebtv-sub-") as tmp_dir:
        fa_sub = await CuteFTPService.download_subtitle(
            remote_sub["remote_dir"], remote_sub["filename"], Path(tmp_dir), remote_sub["server_id"],
        )
        SubtitleService.normalize_subtitle_file(fa_sub)
        return await AutomationService.run_softsub_and_optional_upload(
            raw_video, output_file, fa_sub, en_sub, brand, auto_upload,
            progress_callback=progress_callback, server_id=remote_sub["server_id"],
        )


async def _enqueue_softsub(info: dict, auto_upload: bool, batch_id: str | None = None):
    raw_vid = Path(info["raw_video"])
    out_file = Path(info["output_file"])
    remote_sub = info.get("remote_sub")
    fa_sub = Path(info["fa_sub"]) if info.get("fa_sub") else None
    en_sub = Path(info["en_sub"]) if info.get("en_sub") else None
    brand = cfg.get("branding", "global_title_and_track_name", ".::EmpireBestTv.Com::.")

    return await queue_engine.add_task(
        "mkvtoolnix",
        f"SoftSub [{info['quality_folder']}]: {out_file.name}",
        _run_softsub_with_remote_subtitle if remote_sub else AutomationService.run_softsub_and_optional_upload,
        raw_vid,
        out_file,
        remote_sub if remote_sub else fa_sub,
        en_sub,
        brand,
        auto_upload,
        batch_id=batch_id,
    )


@router.callback_query(F.data.startswith(("pdl:softyes:", "pdl:softlocal:")))
async def cb_pdl_new_quality_softsub_accept(call: CallbackQuery):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.pop(token, None)
    if not info:
        return await call.answer("⚠️ این آیتم منقضی شده است.", show_alert=True)

    auto_upload = call.data.startswith("pdl:softyes:")
    task = await _enqueue_softsub(info, auto_upload)
    out_file = Path(info["output_file"])
    destination = f"☁️ مقصد آپلود پس از اتمام: `{info['remote_soft_dir']}`\n" if auto_upload else ""
    action = "سافت‌ساب و آپلود خودکار" if auto_upload else "سافت‌ساب (بدون آپلود)"
    await call.message.edit_text(
        f"✅ **{action} در صف قرار گرفت!**\n"
        f"📎 فایل خروجی: `{out_file.parent.name}/{out_file.name}`\n"
        f"{destination}"
        f"🆔 کد تسک: `{task.task_id}`",
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("pdl:softno:"))
async def cb_pdl_new_quality_softsub_no(call: CallbackQuery):
    token = call.data.split(":")[2]
    PENDING_POST_DL_ITEMS.pop(token, None)
    await call.message.edit_text("⏭ ساخت سافت‌ساب برای این کیفیت رد شد.")

async def _send_standard_name_confirmation_prompt(
    bot: Bot,
    chat_id: int,
    vid_path: Path,
    suggested_name: str,
    remote_folder_path: str,
    should_auto_upload: bool,
    ask_fullhd_e01_question: bool,
    fullhd_auto_encode: bool = False,
    episode_tag: str = "",
    movie_source_group: dict | None = None,
):
    token = uuid.uuid4().hex[:6]
    PENDING_POST_DL_ITEMS[token] = {
        "type": "confirm_name",
        "vid_path": str(vid_path.resolve()),
        "suggested_name": suggested_name,
        "remote_dir": remote_folder_path,
        "should_auto_upload": should_auto_upload,
        "ask_fullhd_e01": ask_fullhd_e01_question,
        "fullhd_auto_encode": fullhd_auto_encode,
        "episode_tag": episode_tag,
        "movie_source_group": movie_source_group,
    }
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="✅ تایید همین نام استاندارد و ادامه",
            callback_data=f"pdl:stdok:{token}"
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="✏️ نوشتن دستی نام نهایی توسط شما",
            callback_data=f"pdl:custom:{token}"
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="📄 حفظ نام فعلی فایل بدون تغییر",
            callback_data=f"pdl:keep:{token}"
        )
    )

    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"📝 **تایید نام استاندارد فایل دانلودشده**\n"
            f"☁️ مقصد آپلود: `{remote_folder_path}`\n\n"
            f"📂 پوشه: `{vid_path.parent.name}`\n"
            f"📄 **نام فعلی فایل (برای کپی لمس کنید):**\n`{vid_path.name}`\n\n"
            f"✨ **نام استاندارد پیشنهادی (برای کپی لمس کنید):**\n`{suggested_name}`\n\n"
            "👇 لطفاً نام استاندارد را تایید کنید و یا دکمه **«✏️ نوشتن دستی نام نهایی»** را بزنید:"
        ),
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("pdl:mkdirs:"))
async def cb_pdl_create_missing_local_dirs(call: CallbackQuery):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.pop(token, None)
    if not info:
        return await call.answer("⚠️ این پیام منقضی شده است.", show_alert=True)

    base_dir = Path(info["local_base"])
    created = []
    for d_name in info.get("missing_dirs", []):
        p = base_dir / d_name
        p.mkdir(parents=True, exist_ok=True)
        created.append(f"`{d_name}`")

    await call.message.edit_text(
        f"✅ پوشه‌های زیر در مسیر `{base_dir}` همگام با سرور ساخته شدند:\n" + " ، ".join(created),
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("pdl:fhdsrc:"))
async def cb_pdl_movie_fullhd_source_selected(call: CallbackQuery):
    _, _, token, index = call.data.split(":", 3)
    info = PENDING_POST_DL_ITEMS.get(token)
    if not info or info.get("type") != "movie_fullhd_source_selection":
        return await call.answer("این انتخاب منقضی شده است.", show_alert=True)
    try:
        if not index.isdecimal():
            raise ValueError(index)
        source = info["candidates"][int(index)]
    except (ValueError, IndexError):
        return await call.answer("فایل انتخاب‌شده معتبر نیست.", show_alert=True)
    if not source.is_file():
        return await call.answer("فایل انتخاب‌شده دیگر وجود ندارد.", show_alert=True)
    PENDING_POST_DL_ITEMS.pop(token)
    await call.answer()
    await call.message.edit_text(
        f"✅ سورس FullHD انتخاب شد.\n<code>{html.escape(source.name)}</code>",
        parse_mode="HTML",
    )
    await _process_selected_fullhd_source(
        call.bot, call.message.chat.id, source, info["movie_dir"], False, "",
        source_already_handled=True,
    )


@router.callback_query(F.data.startswith("pdl:fhdyes:"))
async def cb_pdl_fullhd_upload_yes(call: CallbackQuery):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.pop(token, None)
    if not info:
        return await call.answer("⚠️ این آیتم منقضی شده است.", show_alert=True)

    vid_path = Path(info["vid_path"])
    remote_dir = info["remote_dir"]
    task = await queue_engine.add_task(
        "upload",
        f"AutoUpload [{remote_dir}]: {vid_path.name}",
        CuteFTPService.upload_path,
        vid_path,
        remote_dir,
        preserve_filename=info.get("preserve_filename", False),
    )
    await call.message.edit_text(
        f"☁️ پوشه مقصد ساخته و آپلود فایل `{vid_path.name}` به مسیر `{remote_dir}` در صف قرار گرفت! (کد: `{task.task_id}`)",
        parse_mode="Markdown"
    )


@router.callback_query(F.data.startswith("pdl:fhdno:"))
async def cb_pdl_fullhd_upload_no(call: CallbackQuery):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.pop(token, None)
    vid_name = Path(info["vid_path"]).name if info else "FullHD"
    await call.message.edit_text(
        f"✅ فایل `{vid_name}` در Workspace باقی ماند و به سرور آپلود نشد.",
        parse_mode="Markdown"
    )


async def _finalize_post_dl_rename_and_upload(
    msg_or_call: Message | CallbackQuery,
    info: dict,
    new_filename: str
):
    vid_path = Path(info["vid_path"])
    if not vid_path.exists():
        text = "❌ فایل مورد نظر روی دیسک یافت نشد!"
        if isinstance(msg_or_call, CallbackQuery):
            return await msg_or_call.message.edit_text(text)
        return await msg_or_call.answer(text)

    if not new_filename.lower().endswith(vid_path.suffix.lower()):
        new_filename = f"{new_filename}{vid_path.suffix}"

    vid_path = _rename_downloaded_video(vid_path, new_filename)

    remote_dir = info["remote_dir"]
    bot = msg_or_call.bot
    chat_id = msg_or_call.message.chat.id if isinstance(msg_or_call, CallbackQuery) else msg_or_call.chat.id

    is_ser, season_or_movie_dir, _ = _resolve_series_or_movie_context(vid_path.parent)
    ep_tag = info.get("episode_tag") or AutomationService.extract_episode_tag(
        vid_path.name, fallback_season=AutomationService.extract_season_num_from_dir(season_or_movie_dir),
    ) or ""

    if info.get("fullhd_auto_encode"):
        confirmation = f"✅ نام فایل FullHD نهایی شد: <code>{html.escape(vid_path.name)}</code>"
        if isinstance(msg_or_call, CallbackQuery):
            await msg_or_call.message.edit_text(confirmation, parse_mode="HTML")
        else:
            await msg_or_call.answer(confirmation, parse_mode="HTML")
        return await _process_selected_fullhd_source(
            bot, chat_id, vid_path, season_or_movie_dir, is_ser, ep_tag,
            preserve_filename=True,
        )

    if info.get("movie_source_group"):
        await _register_named_movie_sources(bot, chat_id, season_or_movie_dir, info["movie_source_group"], vid_path)

    skip_raw = _skip_raw_movie_upload(vid_path, is_ser, season_or_movie_dir)
    if skip_raw:
        done_txt = (
            f"✅ نام فایل نهایی شد: `{vid_path.name}`\n"
            "زیرنویس فارسی پیدا شد. فایل خام فقط روی سیستم می‌ماند."
        )
    elif info.get("ask_fullhd_e01"):
        confirmation = f"✅ نام فایل نهایی شد: <code>{html.escape(vid_path.name)}</code>"
        if isinstance(msg_or_call, CallbackQuery):
            await msg_or_call.message.edit_text(confirmation, parse_mode="HTML")
        else:
            await msg_or_call.answer(confirmation, parse_mode="HTML")
        await _send_missing_remote_folder_upload_prompt(
            bot, chat_id, vid_path, remote_dir, preserve_filename=True,
        )
        return await _check_and_prompt_auto_softsub_for_new_quality(
            bot, chat_id, vid_path, is_ser, season_or_movie_dir, ep_tag,
        )

    elif info.get("should_auto_upload", True):
        task = await queue_engine.add_task(
            "upload",
            f"AutoUpload [{remote_dir}]: {vid_path.name}",
            CuteFTPService.upload_path,
            vid_path,
            remote_dir,
            preserve_filename=True,
        )
        done_txt = (
            f"✅ نام فایل به:\n`{vid_path.name}`\nتغییر یافت و آپلود خودکار آن به مسیر `{remote_dir}` در صف قرار گرفت! (کد: `{task.task_id}`)"
        )
    else:
        done_txt = (
            f"✅ نام فایل به:\n`{vid_path.name}`\nتغییر یافت.\n"
            "ℹ️ آپلود خودکار غیرفعال است؛ فایل در Workspace باقی ماند."
        )

    if isinstance(msg_or_call, CallbackQuery):
        await msg_or_call.message.edit_text(done_txt, parse_mode="Markdown")
    else:
        await msg_or_call.answer(done_txt, parse_mode="Markdown")

    await _check_and_prompt_auto_softsub_for_new_quality(
        bot=bot,
        chat_id=chat_id,
        vid_path=vid_path,
        is_series=is_ser,
        season_or_movie_dir=season_or_movie_dir,
        ep_tag=ep_tag
    )


@router.callback_query(F.data.startswith("pdl:stdok:"))
async def cb_pdl_confirm_standard_name(call: CallbackQuery):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.pop(token, None)
    if not info:
        return await call.answer("⚠️ این آیتم منقضی شده است.", show_alert=True)
    await _finalize_post_dl_rename_and_upload(call, info, info["suggested_name"])


@router.callback_query(F.data.startswith("pdl:keep:"))
async def cb_pdl_keep_original_name(call: CallbackQuery):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.pop(token, None)
    if not info:
        return await call.answer("⚠️ این آیتم منقضی شده است.", show_alert=True)
    orig_name = Path(info["vid_path"]).name
    await _finalize_post_dl_rename_and_upload(call, info, orig_name)


@router.callback_query(F.data.startswith("pdl:custom:"))
async def cb_pdl_ask_custom_name(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    info = PENDING_POST_DL_ITEMS.get(token)
    if not info:
        return await call.answer("⚠️ این آیتم منقضی شده است.", show_alert=True)

    await state.update_data(pdl_active_token=token)
    await state.set_state(DownloadStates.waiting_post_dl_custom_name)
    await call.message.edit_text(
        f"✏️ **ارسال نام دلخواه برای فایل دانلودشده:**\n\n"
        f"🔹 نام پیشنهادی (برای کپی و ویرایش لمس کنید):\n`{info['suggested_name']}`\n\n"
        "لطفاً **نام نهایی فایل** را تایپ و ارسال کنید تا تغییر نام داده شده و در سرور آپلود شود:",
        parse_mode="Markdown"
    )


@router.message(DownloadStates.waiting_post_dl_custom_name)
async def handle_pdl_custom_name_input(message: Message, state: FSMContext):
    custom_name = re.sub(r'[<>:"/\\|?*]', "", (message.text or "").strip()).strip()
    if not custom_name:
        return await message.answer("⚠️ نام وارد شده معتبر نیست. لطفاً دوباره بفرستید:")

    data = await state.get_data()
    token = data.get("pdl_active_token")
    info = PENDING_POST_DL_ITEMS.pop(token, None) if token else None
    await state.clear()

    if not info:
        return await message.answer("⚠️ اطلاعات فایل منقضی شده است.", reply_markup=main_menu_kb())

    await _finalize_post_dl_rename_and_upload(message, info, custom_name)


# ==============================================================================
# مرورگر انتخاب پوشه مقصد دانلود و صف‌بندی هوشمند دانلودها
# ==============================================================================

async def _render_download_folder_browser(
    target_msg_or_call: Message | CallbackQuery,
    state: FSMContext,
    current_dir: Path,
    page: int = 0
):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    AutomationService.ensure_workspace_root_categories()
    current_dir = current_dir.resolve()
    current_dir.mkdir(parents=True, exist_ok=True)

    subfolders = sorted(
        [
            p for p in current_dir.iterdir()
            if p.is_dir() and not p.name.startswith("_") and p.name != "browser_profile"
        ],
        key=lambda x: x.name.lower()
    )

    total_folders = len(subfolders)
    total_pages = max(1, math.ceil(total_folders / BROWSER_PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * BROWSER_PAGE_SIZE
    end_idx = start_idx + BROWSER_PAGE_SIZE

    data = await state.get_data()
    targets = data.get("pending_direct_targets", [])

    await state.set_state(DownloadStates.browsing_download_folder)
    await state.update_data(
        dl_browser_curr_dir=str(current_dir),
        dl_browser_subfolders=[str(f.resolve()) for f in subfolders],
        dl_browser_page=page
    )

    is_root = (current_dir == workspace)
    panel = RichPanel()
    watch = data.get("ipt_watch")
    if watch:
        heading = "مقصد رصد خصوصی"
        summary = f'{code(watch["title"], 120)} · <b>{html.escape(str(watch["quality"]))}</b>'
    else:
        heading = "مقصد دانلود"
        summary = f"<b>{len(targets) or 1} مورد</b> آمادهٔ دانلود"
        if data.get("release_title"):
            summary += f'<br>{code(data["release_title"], 120)}'

    folders = [
        panel.button(f"📁 {smart_middle_truncate(folder.name, 72)}", f"dlnav:open:{idx}")
        for idx, folder in enumerate(subfolders[start_idx:end_idx], start=start_idx)
    ]
    content = [f"<h2>{heading}</h2><p>{summary}</p>", location(current_dir, workspace)]
    if folders:
        content.append(f"<p>{total_folders} پوشه · صفحه {page + 1} از {total_pages}</p>")
        content.append("<p>" + "<br>".join(folders) + "</p>")
    else:
        content.append("<p>این مسیر زیرپوشه‌ای ندارد.</p>")
    if not watch:
        content.append(
            "<details><summary>پس از دانلود چه می‌شود؟</summary>"
            "<p>فایل‌های فشرده استخراج می‌شوند. نام‌گذاری و آپلود بر اساس مسیر متناظر در سرور انجام می‌شود.</p>"
            "</details>"
        )
    content.append("<footer>برای رفتن به زیرپوشه، نام آن را بزنید. دکمهٔ پایین همین مسیر را تأیید می‌کند.</footer>")
    kb = download_folder_tree_browser_kb(subfolders, current_dir, is_root, page=page, watch=bool(watch))
    await panel.show(target_msg_or_call, "".join(content), kb)


def _download_receipt(task_ids: list[str]) -> str:
    first = queue_engine.tasks.get(task_ids[0]) if task_ids else None
    if first and first.batch_id:
        return f"شناسه دسته: {first.batch_id}"
    return "شناسه‌ها: " + ", ".join(task_ids)


async def _watch_series_downloads(bot, chat_id, batch_id, tasks):
    # Keep object references even if the user clears completed queue history.
    while any(not task.is_finished for task in tasks):
        await asyncio.sleep(1)
    videos = [video for task in tasks if not task.error and not task.is_cancelled
              for video in (task.result or []) if video.is_file()]
    failed = sum(bool(t.error or t.is_cancelled) for t in tasks)
    duplicates = sum(t.result == [] for t in tasks)
    note = f"خطا یا لغو {failed} · بدون فایل جدید {duplicates}"
    if not videos:
        await bot.send_message(chat_id, f"📦 {batch_id}\nفایل جدیدی برای پردازش نیست.\n{note}")
        return
    await _prepare_series_review(bot, chat_id, batch_id, videos, note)


async def _prepare_series_review(bot, chat_id, batch_id, videos, note=""):
    dest = videos[0].parent
    _, season, title = _resolve_series_or_movie_context(dest)
    remote = AutomationService.compute_server_remote_dir_for_local_path(dest)
    try:
        await _check_and_notify_missing_local_folders(bot, chat_id, season)
    except Exception:
        logging.exception("Could not compare season folders for %s", batch_id)
    try:
        remote_info = await CuteFTPService.inspect_remote_dir(remote)
    except Exception:
        logging.exception("Could not inspect destination for %s", batch_id)
        remote_info = {}
    fallback = AutomationService.extract_season_num_from_dir(season)
    items = []
    errors = 0
    for video in videos:
        tag = AutomationService.extract_episode_tag(video.name, fallback_season=fallback) or ""
        suggested = video.name
        soft = None
        if tag:
            try:
                suggested = AutomationService.match_filename_from_server_siblings(
                    remote_info.get("files", []), tag, video.suffix, dest.name,
                ) or await AutomationService.build_standard_raw_filename_for_folder(
                    video, dest.name, title, tag, is_series=True,
                )
                suggested = safe_basename(suggested, video.name)
            except Exception:
                logging.exception("Cannot suggest a name for %s", video)
                errors += 1
            try:
                soft = await _softsub_info(video, True, season, tag)
            except Exception:
                logging.exception("Cannot check subtitles for %s", video)
                errors += 1
        items.append(dict(video=video, tag=tag, suggested=suggested, soft=soft))
    if errors:
        note += f"\n⚠️ خطا در بررسی نام یا زیرنویس‌ {errors} مورد"
    exists = remote_info.get("exists")
    review = dict(chat_id=chat_id, season=season, title=title, remote=remote, exists=exists,
                  items=items, names=[item["suggested"] for item in items], note=note,
                  upload=bool(exists and cfg.get("cuteftp", "auto_upload_after_download", True)),
                  soft="no", fullhd=dest.name.casefold() == "fullhd", encode=False)
    SERIES_REVIEWS[batch_id] = review
    await bot.send_message(chat_id, **_series_panel(batch_id, review))


def _series_panel(token, review, page=0):
    items = review["items"]
    pages = math.ceil(len(items) / 5)
    page = max(0, min(page, pages - 1))
    kb = InlineKeyboardBuilder()

    def button(label, action):
        return InlineKeyboardButton(text=label, callback_data=f"series:{token}:{action}")

    lines = [
        f"📦 <b>{html.escape(review['title'])} · {len(items)} فایل</b>  <code>{token}</code>",
        html.escape(review["note"]),
        f"☁️ <code>{html.escape(review['remote'])}</code>",
    ]
    if not review["exists"]:
        lines.append("در صورت انتخاب آپلود، پوشهٔ مقصد در صورت نیاز ساخته می‌شود.")
    lines.append(f"\n<b>پیش‌نمایش نام‌ها · صفحه {page + 1} از {pages}</b>")
    for index in range(page * 5, min(len(items), (page + 1) * 5)):
        item = items[index]
        original = item["video"].name
        name = review["names"][index]
        lines.append(f"{index+1}. <code>{html.escape(original)}</code>")
        if original != name:
            lines.append(f"↳ <code>{html.escape(name)}</code>")
    if pages > 1:
        kb.row(*(button(label, f"page{n}") for label, n in (("⬅️ قبلی", page-1), ("بعدی ➡️", page+1))
                 if 0 <= n < pages))
    kb.row(button("نام پیشنهادی", "std"), button("نام اصلی", "keep"), button("✏️ الگو", "custom"))
    kb.row(button("✅ آپلود فایل‌های اصلی" if review["upload"] else "⬜ آپلود فایل‌های اصلی", "upload"))
    count = sum(bool(item["soft"]) for item in items)
    lines.append(f"\nزیرنویس فارسی برای {count} از {len(items)} فایل پیدا شد.")
    if count:
        kb.row(*(button(("✅ " if review["soft"] == code else "") + label, code)
                 for code, label in (("no", "بدون سافت‌ساب"), ("local", "فقط ساخت"), ("yes", "ساخت و آپلود"))))
    if review["fullhd"]:
        kb.row(button(("✅ " if review["encode"] else "⬜ ") + "انکود و آپلود کیفیت‌های EBTV و زیرنویس انگلیسی", "encode"))
    lines.append("تنظیمات برای همهٔ صفحه‌ها اعمال می‌شود.")
    kb.row(button(f"تأیید و اجرا برای {len(items)} فایل", "apply"), button("انصراف", "cancel"))
    return dict(text="\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")


def _series_names(items, pattern):
    names = []
    for item in items:
        video, tag = item["video"], item["tag"]
        if not tag:
            raise ValueError("شمارهٔ بعضی قسمت‌ها مشخص نیست. نام اصلی یا پیشنهادی را انتخاب کنید.")
        episode = tag.split("E")[1]
        name = pattern.replace("{tag}", tag).replace("*", episode)
        if name.lower().endswith(video.suffix.lower()):
            name = name[:-len(video.suffix)]
        if "*" not in pattern and "{tag}" not in pattern:
            name += "." + tag
        name += video.suffix
        if name != safe_basename(name) or len(name) > 255:
            raise ValueError("نام نامعتبر است. الگوی دیگری بفرستید.")
        names.append(name)
    if len(set(map(str.casefold, names))) != len(names):
        raise ValueError("نام تکراری است. از الگوی دیگری استفاده کنید.")
    return names


@router.callback_query(F.data.startswith("series:"))
async def cb_series_review(call: CallbackQuery, state: FSMContext):
    _, token, action = call.data.split(":")
    review = SERIES_REVIEWS.get(token)
    if not review or review["chat_id"] != call.message.chat.id:
        return await call.answer("این دسته قبلاً بررسی شده یا منقضی شده است.", show_alert=True)
    if action == "custom":
        await state.set_state(DownloadStates.waiting_series_pattern)
        await state.update_data(series_token=token, series_message_id=call.message.message_id)
        await call.answer()
        return await call.message.answer(
            "الگوی نام را بفرستید. نمونه‌ <code>Show.{tag}.720p</code> یا <code>Show.S01E*.720p</code>\n"
            "به جای {tag} فصل و قسمت و به جای * شمارهٔ واقعی قسمت قرار می‌گیرد. "
            "بدون این علامت‌ها فصل و قسمت به انتهای نام اضافه می‌شود. پسوند حفظ می‌شود.",
            parse_mode="HTML",
        )
    if action in ("apply", "cancel"):
        SERIES_REVIEWS.pop(token)
    if (await state.get_data()).get("series_token") == token:
        await state.clear()
    if action == "cancel":
        await call.answer()
        return await call.message.edit_text("عملیات دسته‌ای لغو شد. فایل‌ها با نام اصلی در سیستم ماندند.")
    if action == "apply":
        return await _apply_series_review(call, token, review)
    page = 0
    if action.startswith("page"):
        page = int(action[4:])
    elif action in ("std", "keep"):
        review["names"] = [i["video"].name if action == "keep" else i["suggested"] for i in review["items"]]
    elif action in ("yes", "local", "no"):
        review["soft"] = action
    elif action in ("upload", "encode"):
        review[action] = not review[action]
    await call.answer()
    panel = _series_panel(token, review, page)
    try:
        await call.message.edit_text(**panel)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@router.message(DownloadStates.waiting_series_pattern)
async def handle_series_pattern(message: Message, state: FSMContext):
    data = await state.get_data()
    token = data.get("series_token")
    review = SERIES_REVIEWS.get(token)
    if not review or review["chat_id"] != message.chat.id:
        await state.clear()
        return await message.answer("این دسته منقضی شده است.")
    pattern = (message.text or "").strip()
    if not pattern:
        return await message.answer("الگوی نام را به صورت متن بفرستید.")
    try:
        review["names"] = _series_names(review["items"], pattern)
    except ValueError as exc:
        return await message.answer(str(exc))
    await state.clear()
    try:
        await message.bot.edit_message_text(chat_id=message.chat.id, message_id=data["series_message_id"],
                                            **_series_panel(token, review))
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _apply_series_review(call, token, review):
    items = review["items"]
    sources = [item["video"] for item in items]
    try:
        finals = rename_files_to(sources, [v.with_name(n) for v, n in zip(sources, review["names"])])
    except (ValueError, OSError) as exc:
        SERIES_REVIEWS[token] = review
        return await call.answer(f"تغییر نام انجام نشد. {exc}"[:190], show_alert=True)
    await call.answer("در حال ثبت دسته…")
    renamed = dict(zip(sources, finals))
    for task in queue_engine.tasks.values():
        if task.batch_id == token and task.queue_type == "download" and task.result:
            task.result = [renamed.get(path, path) for path in task.result]
            task.download_name = ", ".join(path.name for path in task.result)
    uploads = softsubs = encodes = errors = 0
    for item, video in zip(items, finals):
        if review["upload"]:
            try:
                await queue_engine.add_task(
                    "upload", f"Upload: {video.name}", CuteFTPService.upload_path,
                    video, review["remote"], preserve_filename=True, batch_id=token,
                )
                uploads += 1
            except Exception:
                logging.exception("Cannot queue upload for %s", video)
                errors += 1
        soft = item["soft"]
        if review["fullhd"] and review["encode"] and item["tag"]:
            try:
                args = (call.bot, review["chat_id"], video, review["season"], True, item["tag"])
                english = await _extract_and_queue_fullhd_english_subtitle(*args, batch_id=token)
                if english and soft:
                    soft["en_sub"] = str(english)
                encodes += await _schedule_fullhd_destination_automation(
                    *args, automated_background=True, series_batch_id=token,
                ) or 0
            except Exception:
                logging.exception("Cannot queue FullHD automation for %s", video)
                errors += 1
        if soft and review["soft"] != "no":
            try:
                soft["raw_video"] = str(video)
                output = AutomationService.build_softsub_filename(video, preserve_name=True)
                soft["output_file"] = str(Path(soft["output_file"]).with_name(output))
                await _enqueue_softsub(soft, review["soft"] == "yes", token)
                softsubs += 1
            except Exception:
                logging.exception("Cannot queue SoftSub for %s", video)
                errors += 1
    jobs = [t for t in queue_engine.tasks.values() if t.batch_id == token and t.queue_type != "download"]
    if jobs:
        monitor = asyncio.create_task(_watch_fullhd_batch_notification(
            call.bot, review["chat_id"], token, review["title"], jobs, [],
        ))
        _ACTIVE_FULLHD_BATCH_MONITORS.add(monitor)
        monitor.add_done_callback(_release_fullhd_monitor)
    soft_label = "سافت‌ساب و آپلود" if review["soft"] == "yes" else "سافت‌ساب"
    await call.message.edit_text(
        f"📦 {token} · نام {len(items)} فایل نهایی شد.\n"
        f"آپلود اصلی {uploads} · {soft_label} {softsubs} · انکود {encodes} · خطای ثبت {errors}",
        reply_markup=_fullhd_status_markup(),
    )


async def _enqueue_batch_downloads(
    bot: Bot, chat_id: int, targets: list[str], dest_dir: Path, telegram_file_id: str | None = None,
    *, private_torrent: bool = False, release_title: str = "", priority_top: bool = False,
) -> list[str]:
    tasks = []
    groups = [[t] for t in targets] if private_torrent or telegram_file_id else list(download_groups(targets))
    total = len(groups)
    grouped = total > 1 and _resolve_series_or_movie_context(dest_dir)[0]
    batch_id = "series-" + uuid.uuid4().hex[:10] if grouped else None
    for idx, links in enumerate(groups, start=1):
        t_link = links[0]
        label = f"دانلود هوشمند [{idx}/{total}] در {dest_dir.name}" if total > 1 else f"دانلود هوشمند در {dest_dir.name}"
        task = await queue_engine.add_task(
            "download",
            label,
            _smart_download_pipeline_job,
            bot,
            chat_id,
            t_link,
            dest_dir,
            telegram_file_id=telegram_file_id,
            private_torrent=private_torrent,
            priority_top=priority_top,
            batch_id=batch_id, defer_series_review=grouped,
            download_name=t_link if telegram_file_id else release_title,
            archive_links=links if len(links) > 1 else None,
        )
        task.manual_eztv_key = eztv_tracker_service.manual_release_key(download_display_name(task), dest_dir)
        tasks.append(task)
    if grouped:
        monitor = asyncio.create_task(_watch_series_downloads(bot, chat_id, batch_id, tasks))
        _ACTIVE_FULLHD_BATCH_MONITORS.add(monitor)
        monitor.add_done_callback(_release_fullhd_monitor)
    return [task.task_id for task in tasks]


# ==================== ۲. دانلود لینک مستقیم / تورنت / مگا / گوگل درایو ====================
@router.callback_query(F.data == "menu:direct_dl")
async def cb_direct_dl(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.clear()
    await state.set_state(DownloadStates.waiting_direct_link)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="فهرست فیلم و سریال IPTorrents", callback_data="ipt:feed"))
    kb.row(
        InlineKeyboardButton(text="رصد خودکار", callback_data="ipt:watch:0"),
        InlineKeyboardButton(text="تورنت خصوصی", callback_data="ipt:manual"),
    )
    kb.row(InlineKeyboardButton(text="🔙 منوی اصلی", callback_data="menu:home"))
    content = (
        "<h2>دانلود لینک یا تورنت</h2>"
        "<p>لینک یا فایل <code>.torrent</code> را همین‌جا بفرستید."
        "<br>برای دانلود گروهی، <mark>هر لینک را در یک خط</mark> از یک پیام بگذارید.</p>"
        "<details><summary>لینک‌های پشتیبانی‌شده و تأیید مرورگر</summary>"
        "<p>لینک مستقیم، Magnet، Mega.nz، Google Drive و FileQ پذیرفته می‌شوند. "
        "اگر FileQ تأیید خواست، مرورگر دستگاهی را که ربات روی آن اجرا می‌شود باز کنید.</p>"
        "<p>برای دریافت لینک Exeygo، لینک دکمهٔ دانلود PSA با مسیر <code>/goto/</code> را جداگانه بفرستید.</p>"
        "</details>"
        "<details><summary>سریال و آرشیو چندپارته</summary>"
        "<p>برای آرشیو چندپارته، همهٔ لینک‌ها را در یک پیام بفرستید. نام هر پارت باید در لینک مشخص باشد.</p>"
        "<p>در پوشهٔ فصل، نام‌گذاری، آپلود و سافت‌ساب را پس از دانلود برای کل دسته انتخاب می‌کنید. "
        "نام‌های پیشنهادی از قسمت‌های قبلی سرور یا الگوی استاندارد گرفته می‌شوند.</p></details>"
        "<details><summary>تغییر نام روی سرور</summary>"
        "<p>لینک کامل فایل روی سرور مقصد را بفرستید تا نام تازه را وارد کنید.</p></details>"
        "<footer>برای سید مداوم، گزینهٔ تورنت خصوصی را انتخاب کنید.</footer>"
    )
    await RichPanel().show(call, content, kb.as_markup())


@router.callback_query(F.data.regexp(r"^ipt:watch:\d+(?::[a-f0-9]{12})?$"))
async def cb_private_watch(call: CallbackQuery, state: FSMContext):
    service = eztv_tracker_service.ipt_watch
    _, _, page, *cancel = call.data.split(":")
    chat_id, user_id = call.message.chat.id, call.from_user.id
    notice = None
    try:
        if cancel:
            removed = await service.cancel(chat_id, user_id, cancel[0])
            notice = "رصد لغو شد." if removed else "این درخواست دیگر فعال نیست."
        items = list(service.pending(chat_id, user_id).items())
    except (OSError, ValueError):
        return await call.answer("خواندن یا ذخیرهٔ فهرست رصد ناموفق بود.", show_alert=True)
    await call.answer(notice)
    await state.clear()
    await state.set_state(DownloadStates.waiting_private_watch)
    size = 8
    pages = max(1, math.ceil(len(items) / size))
    page = min(int(page), pages - 1)
    lines = [
        "🔔 رصد و دانلود خودکار IPTorrents",
        "نام فیلم یا سریال و کیفیت را در یک خط بفرستید، سپس پوشهٔ مقصد را انتخاب کنید.",
        "Dune 2021 2160p\nSeverance S02E03 FullHD",
        "کیفیت‌ها: 2160p (4K)، 1080p (FullHD)، 720p و 480p",
        f"RSS بلافاصله و سپس هر {service.interval} ثانیه بررسی می‌شود. "
        "اولین مورد مطابق به ابتدای صف می‌رود و رصد پایان می‌یابد. "
        "برای قسمت مشخص، شمارهٔ فصل و قسمت را هم بنویسید.",
        f"در انتظار: {len(items)} مورد · صفحهٔ {page + 1} از {pages}",
    ]
    kb = InlineKeyboardBuilder()
    for index, (key, item) in enumerate(items[page * size:(page + 1) * size], page * size + 1):
        label = f"{item['title']} {item['quality']}"
        lines.append(f"{index}. {label}\n📂 {item['destination'][-140:]}")
        kb.row(InlineKeyboardButton(text=f"❌ لغو {index}. {label[:45]}", callback_data=f"ipt:watch:{page}:{key}"))
    if pages > 1:
        kb.row(*(InlineKeyboardButton(text=label, callback_data=f"ipt:watch:{number}")
                 for number, label in ((page - 1, "قبلی"), (page + 1, "بعدی")) if 0 <= number < pages))
    kb.row(InlineKeyboardButton(text="بازگشت", callback_data="menu:direct_dl"))
    await call.message.edit_text("\n\n".join(lines), reply_markup=kb.as_markup(), parse_mode=None)


@router.message(DownloadStates.waiting_private_watch)
async def handle_private_watch(message: Message, state: FSMContext):
    try:
        title, quality = parse_watch_query(message.text or "")
    except ValueError as exc:
        return await message.answer(str(exc))
    await state.update_data(ipt_watch=dict(title=title, quality=quality))
    await _render_download_folder_browser(message, state, Path(cfg.get("paths", "workspace_dir")))


@router.callback_query(F.data == "ipt:manual")
async def cb_private_input(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(DownloadStates.waiting_private_torrent)
    await call.message.edit_text(
        "فایل .torrent، مگنت یا لینک مستقیم دانلود تورنت خصوصی را ارسال کنید. "
        "برای چند لینک، هر کدام را در یک خط بفرستید.\n"
        "اصل فایل برای سید در qBittorrent می‌ماند و کپی آن در مقصد پردازش می‌شود."
    )
    await call.answer()


async def _private_feed_page(message: Message, items: list[dict], page: int):
    size = 8
    pages = max(1, math.ceil(len(items) / size))
    page = max(0, min(page, pages - 1))
    start = page * size
    kb = InlineKeyboardBuilder()
    lines = [f"🔐 فیلم و سریال IPTorrents | صفحه {page + 1} از {pages}"]
    for index, item in enumerate(items[start:start + size], start):
        title = item["title"]
        lines.append(f"{index + 1}. {title[:250]}")
        kb.row(InlineKeyboardButton(text=f"{index + 1}. {title[:55]}", callback_data=f"ipt:pick:{index}"))
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="قبلی", callback_data=f"ipt:page:{page - 1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="بعدی", callback_data=f"ipt:page:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text="بازگشت", callback_data="menu:direct_dl"))
    lines.append("برای انتخاب مقصد روی عنوان بزنید." if items else "مورد قابل دانلودی پیدا نشد.")
    await message.edit_text("\n\n".join(lines), reply_markup=kb.as_markup(), parse_mode=None, disable_web_page_preview=True)


@router.callback_query(F.data == "ipt:feed")
async def cb_private_feed(call: CallbackQuery, state: FSMContext):
    await call.answer("در حال خواندن RSS خصوصی…")
    try:
        releases = await eztv_tracker_service.fetch_iptorrents()
    except RuntimeError as exc:
        return await call.message.answer(str(exc))
    items = [{"title": item["title"], "link": item["link"]} for item in releases]
    await state.clear()
    await state.set_state(DownloadStates.browsing_private_feed)
    await state.update_data(ipt_items=items, ipt_message_id=call.message.message_id)
    await _private_feed_page(call.message, items, 0)


@router.callback_query(DownloadStates.browsing_private_feed, F.data.regexp(r"^ipt:(page|pick):\d+$"))
async def cb_private_selection(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    items = data.get("ipt_items", [])
    _, action, number = call.data.split(":")
    index = int(number)
    if call.message.message_id != data.get("ipt_message_id") or index >= len(items):
        return await call.answer("فهرست منقضی شده است.", show_alert=True)
    await call.answer()
    if action == "page":
        return await _private_feed_page(call.message, items, index)
    item = items[index]
    await state.clear()
    await state.update_data(pending_direct_targets=[item["link"]], private_torrent=True, release_title=item["title"])
    await _render_download_folder_browser(call, state, Path(cfg.get("paths", "workspace_dir")))


async def _save_torrent(message: Message) -> Path:
    directory = cfg.data_dir / "_incoming_torrents" / uuid.uuid4().hex
    directory.mkdir(parents=True)
    path = directory / safe_basename(message.document.file_name, "download.torrent")
    try:
        await message.bot.download(message.document, destination=path)
    except (Exception, asyncio.CancelledError):
        path.unlink(missing_ok=True)
        directory.rmdir()
        raise
    return path


@router.message(DownloadStates.waiting_private_torrent)
@router.message(DownloadStates.waiting_direct_link)
async def handle_direct_link_input(message: Message, state: FSMContext):
    if message.document and message.document.file_name and message.document.file_name.lower().endswith(".torrent"):
        t_path = await _save_torrent(message)
        targets = [str(t_path.resolve())]
    elif message.text:
        targets = _extract_batch_links(message.text)
        if not targets:
            return await message.answer("⚠️ هیچ لینک معتبری در پیام شما یافت نشد! لطفاً لینک‌ها را با `http://`، `https://` یا `magnet:?` ارسال کنید:")
    else:
        return await message.answer("⚠️ لطفاً لینک یا فایل `.torrent` ارسال کنید:")

    private = await state.get_state() == DownloadStates.waiting_private_torrent.state
    await state.clear()
    if private:
        await state.update_data(pending_direct_targets=targets, private_torrent=True)
        return await _render_download_folder_browser(message, state, Path(cfg.get("paths", "workspace_dir")))
    await _route_link_input(message, state, targets)


async def _route_link_input(message: Message, state: FSMContext, targets: list[str]):
    if any(is_psa_link(url) for url in targets):
        if len(targets) != 1:
            return await message.answer("لینک‌های دانلود PSA را جداگانه و هر کدام در یک پیام بفرستید.")
        return await _handle_psa(message, targets[0])
    if len(targets) == 1 and is_hairmova_link(targets[0]):
        return await _handle_hairmova(message, targets[0])
    target = CuteFTPService.resolve_public_file(targets[0]) if len(targets) == 1 else None
    if not target:
        return await _show_link_purpose_prompt(message, targets)

    directory, _, name = target["path"].rpartition("/")
    await state.update_data(remote_rename=target)
    await state.set_state(DownloadStates.waiting_remote_name)
    kb = InlineKeyboardBuilder()
    kb.button(text="لغو تغییر نام", callback_data="menu:home")
    await message.answer(
        f"✏️ تغییر نام روی <b>{html.escape(target['server_name'])}</b>\n"
        f"📂 <code>{html.escape(directory or '/')}</code>\n"
        f"نام فعلی:\n<code>{html.escape(name)}</code>\n\n"
        f"نام جدید را بدون مسیر بفرستید. پسوند <code>{html.escape(Path(name).suffix)}</code> حفظ می‌شود.",
        parse_mode="HTML", reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("psa:cancel:"))
async def cb_cancel_psa(call: CallbackQuery):
    job = _PSA_JOBS.get(call.message.chat.id)
    if not job or job[0] != call.data.split(":")[-1] or job[1].done():
        return await call.answer("این بررسی پایان یافته است.")
    job[1].cancel()
    await call.answer("توقف بررسی PSA")


async def _handle_psa(message: Message, url: str):
    chat_id = message.chat.id
    if chat_id in _PSA_JOBS:
        return await message.answer("بررسی لینک قبلی PSA هنوز ادامه دارد. برای توقف، دکمهٔ لغو را بزنید.")
    token = uuid.uuid4().hex[:12]
    kb = InlineKeyboardBuilder()
    kb.button(text="لغو بررسی PSA", callback_data=f"psa:cancel:{token}")

    async def run():
        status = await message.answer(
            "در حال بررسی لینک PSA… تا رسیدن به Exeygo دوباره تلاش می‌کنم.",
            reply_markup=kb.as_markup(),
        )
        try:
            result = await resolve_psa(url, message.answer)
        except asyncio.CancelledError:
            await status.edit_text("بررسی لینک PSA لغو شد.")
            raise
        except PSAError as exc:
            await status.edit_text(str(exc))
        else:
            await message.answer(result, disable_web_page_preview=True)
            await status.edit_text("✅ لینک Exeygo ارسال شد.")

    task = asyncio.create_task(run())
    _PSA_JOBS[chat_id] = (token, task)
    try:
        await task
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
    finally:
        _PSA_JOBS.pop(chat_id, None)


async def _handle_hairmova(message: Message, url: str):
    chat_id = message.chat.id
    if chat_id in _HAIRMOVA_CHATS:
        return await message.answer("یک لینک Hairmova در همین گفت‌وگو در حال بررسی است.")
    _HAIRMOVA_CHATS.add(chat_id)
    try:
        status = await message.answer("در حال باز کردن لینک Hairmova…")
        try:
            result = await resolve_hairmova(url, status.edit_text)
        except HairmovaError as exc:
            await status.edit_text(str(exc), disable_web_page_preview=True)
        else:
            formatted = html.escape(result)
            if result.startswith(("https://", "http://")):
                body = f"لینک مقصد Hairmova\n{formatted}"
            else:
                body = f"کد Hairmova\n<code>{formatted}</code>"
            await message.answer(
                body,
                parse_mode="HTML", disable_web_page_preview=True,
            )
            await status.edit_text("مسیر Hairmova کامل شد.")
    finally:
        _HAIRMOVA_CHATS.discard(chat_id)


@router.message(DownloadStates.waiting_remote_name)
async def handle_remote_name(message: Message, state: FSMContext):
    target = (await state.get_data()).get("remote_rename")
    if not target:
        await state.clear()
        return await message.answer("لطفاً لینک فایل را دوباره بفرستید.", reply_markup=main_menu_kb())
    try:
        url = await CuteFTPService.rename_public_file(target, (message.text or "").strip())
    except (ValueError, FileExistsError) as exc:
        return await message.answer(f"⚠️ {exc}", parse_mode=None)
    except FileNotFoundError:
        result = "⚠️ فایل روی سرور پیدا نشد. لینک را بررسی کنید."
    except Exception:
        logging.exception("Remote rename failed on %s", target["server_id"])
        result = "⚠️ تغییر نام از سرور تأیید نشد. مسیر فایل و دسترسی FTP را بررسی کنید."
    else:
        result = f"✅ نام فایل روی سرور تغییر کرد.\nلینک جدید:\n{url}"
    await state.clear()
    await message.answer(result, parse_mode=None, reply_markup=main_menu_kb())


@router.callback_query(DownloadStates.browsing_download_folder, F.data.startswith("dlnav:page:"))
async def cb_dlnav_change_page(call: CallbackQuery, state: FSMContext):
    await call.answer()
    page = int(call.data.split(":")[2])
    data = await state.get_data()
    curr = Path(data.get("dl_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await _render_download_folder_browser(call, state, curr, page=page)


@router.callback_query(DownloadStates.browsing_download_folder, F.data.startswith("dlnav:open:"))
async def cb_dlnav_open_subfolder(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    subfolders = data.get("dl_browser_subfolders", [])
    if not 0 <= idx < len(subfolders):
        return await call.answer("فهرست تغییر کرده است. دوباره پوشه را باز کنید.")
    await call.answer()
    target_dir = Path(subfolders[idx]).resolve()
    if AutomationService.SEASON_DIR_REGEX.match(target_dir.name):
        parts_low = [part.casefold() for part in target_dir.parts]
        category = "Anime" if "anime" in parts_low else "Series"
        await AutomationService.create_season_structure_from_server(
            target_dir,
            category=category,
        )
    await _render_download_folder_browser(call, state, target_dir, page=0)


@router.callback_query(DownloadStates.browsing_download_folder, F.data == "dlnav:up")
async def cb_dlnav_up(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    curr = Path(data.get("dl_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent = curr.parent if curr != workspace else workspace
    await _render_download_folder_browser(call, state, parent, page=0)


@router.callback_query(DownloadStates.browsing_download_folder, F.data == "dlnav:select_here")
async def cb_dlnav_select_here(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    chosen_dir = Path(data.get("dl_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()
    chosen_dir.mkdir(parents=True, exist_ok=True)

    if watch := data.get("ipt_watch"):
        try:
            added = await eztv_tracker_service.ipt_watch.add(
                call.message.chat.id, call.from_user.id, watch["title"], watch["quality"], chosen_dir,
            )
        except (OSError, ValueError) as exc:
            error = str(exc) if isinstance(exc, ValueError) else "ذخیرهٔ درخواست ناموفق بود."
            return await call.answer(error[:190], show_alert=True)
        await state.clear()
        await call.answer()
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="🔔 مشاهده، لغو یا افزودن رصد", callback_data="ipt:watch:0"))
        kb.row(InlineKeyboardButton(text="منوی اصلی", callback_data="menu:home"))
        status = "✅ رصد شروع شد." if added else "این درخواست از قبل فعال است."
        return await call.message.edit_text(
            f"{status}\n{watch['title']} {watch['quality']}\n📂 {chosen_dir}",
            reply_markup=kb.as_markup(), parse_mode=None,
        )

    targets = data.get("pending_direct_targets", [])
    if not targets and data.get("pending_direct_target"):
        targets = [data["pending_direct_target"]]

    await call.answer()
    task_ids = await _enqueue_batch_downloads(
        call.bot, call.message.chat.id, targets, chosen_dir, data.get("telegram_video_id"),
        private_torrent=data.get("private_torrent", False), release_title=data.get("release_title", ""),
    )
    await state.clear()

    ids_str = _download_receipt(task_ids)
    remote_eq = AutomationService.compute_server_remote_dir_for_local_path(chosen_dir)
    panel = RichPanel()
    content = (
        f"<h2>{len(task_ids)} دانلود به صف اضافه شد</h2>"
        f"<p>ذخیره در<br>{code(chosen_dir, 512)}</p>"
        f"<p>مقصد سرور<br>{code(remote_eq, 512)}</p>"
        f"<details><summary>شناسه‌های پیگیری</summary><p>{code(ids_str, 1500)}</p></details>"
    )
    await panel.show(call, content, main_menu_kb())


@router.callback_query(DownloadStates.browsing_download_folder, F.data == "dlnav:mkdir_here")
async def cb_dlnav_mkdir_here(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr_dir = data.get("dl_browser_curr_dir", cfg.get("paths", "workspace_dir"))
    await state.set_state(DownloadStates.waiting_new_dl_subfolder_name)

    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔙 بازگشت به مرورگر پوشه", callback_data="dlnav:resume"))
    await call.message.edit_text(
        f"➕ **ساخت پوشه جدید در مسیر:**\n`{curr_dir}`\n\n"
        "✏️ نام پوشه را ارسال کنید. اگر نام فصل مثل `S01` باشد، برنامه پوشه‌های کیفیت را از مسیر متناظر سرور می‌خواند و همان ساختار را در Workspace می‌سازد:",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "dlnav:resume")
async def cb_dlnav_resume(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    curr_dir = Path(data.get("dl_browser_curr_dir", cfg.get("paths", "workspace_dir")))
    await _render_download_folder_browser(call, state, curr_dir, page=data.get("dl_browser_page", 0))


@router.message(DownloadStates.waiting_new_dl_subfolder_name)
async def handle_new_dl_subfolder_name(message: Message, state: FSMContext):
    raw_name = re.sub(r'[<>:"|?*]', "", (message.text or "").strip()).strip().lstrip("/\\")
    if not raw_name:
        return await message.answer("⚠️ نام پوشه معتبر نیست. لطفاً دوباره ارسال کنید:")

    data = await state.get_data()
    curr_dir = Path(data.get("dl_browser_curr_dir", cfg.get("paths", "workspace_dir"))).resolve()

    # ایجاد فصل جدید از داخل S01 یا زیرپوشه‌های آن باید در کنار S01 انجام شود.
    if AutomationService.SEASON_DIR_REGEX.match(raw_name):
        for ancestor in (curr_dir, curr_dir.parent, curr_dir.parent.parent):
            if ancestor and AutomationService.SEASON_DIR_REGEX.match(ancestor.name):
                curr_dir = ancestor.parent
                break

    new_dir = (curr_dir / raw_name).resolve()
    root = Path(cfg.get("paths", "workspace_dir")).resolve()
    if root not in new_dir.parents or any(safe_basename(part) != part for part in Path(raw_name).parts) or not Path(raw_name).parts:
        return await message.answer("مسیر پوشه معتبر نیست.")
    new_dir.mkdir(parents=True, exist_ok=True)

    parts_low = [p.lower() for p in new_dir.parts]
    if ("movies" in parts_low or "movie" in parts_low) and new_dir.parent.name.lower() in ("movies", "movie"):
        AutomationService.create_movie_structure(new_dir)
    elif AutomationService.SEASON_DIR_REGEX.match(new_dir.name):
        category = "Anime" if "anime" in parts_low else "Series"
        await AutomationService.create_season_structure_from_server(
            new_dir,
            category=category,
        )

    await message.answer(f"✅ پوشه `{new_dir.name}` ساخته شد و وارد آن شدید!", parse_mode="Markdown")
    await _render_download_folder_browser(message, state, new_dir, page=0)


# ==================== ۳. استخراج زیرنویس ====================
@router.callback_query(F.data == "menu:link_extract_sub")
async def cb_link_extract_sub_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text(
        "📤 **بخش استخراج زیرنویس از فیلم**\n\n"
        "لطفاً روش مورد نظر خود را انتخاب کنید:\n"
        "1️⃣ **از فایل موجود در دایرکتوری:** انتخاب فیلم از داخل پوشه‌های سرور و دریافت زیرنویس‌های داخل آن.\n"
        "2️⃣ **از طریق لینک دانلود (تکی یا Batch):** ارسال یک یا چند لینک تا دانلود شده، زیرنویس‌هایشان در چت ارسال شود و پوشه موقتشان خودکار پاک گردد.",
        reply_markup=extract_sub_entry_kb(),
        parse_mode="Markdown"
    )


async def _render_local_extract_browser(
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

    await state.set_state(DownloadStates.browsing_local_for_sub_extract)
    await state.update_data(
        ext_browse_dir=str(browse_dir),
        ext_dir_folders=[str(f.resolve()) for f in folders],
        ext_dir_videos=[str(v.resolve()) for v in videos],
        ext_browse_page=page
    )

    is_root = (browse_dir == workspace)

    full_lines = []
    for kind, orig_idx, path_obj in combined[start_idx:end_idx]:
        if kind == "dir":
            full_lines.append(f"`[{orig_idx+1}]` 📁 `{path_obj.name}`")
        else:
            size_mb = path_obj.stat().st_size / (1024 * 1024)
            full_lines.append(f"`[F{orig_idx+1}]` 🎬 `{path_obj.name}` _({size_mb:.1f} MB)_")

    details_block = "\n".join(full_lines) if full_lines else "_(در این مسیر پوشه یا فایل ویدئویی وجود ندارد)_"
    page_badge = f" (صفحه {page + 1} از {total_pages} - کل: {total_items})" if total_pages > 1 else ""

    msg_text = (
        f"📂 **استخراج زیرنویس از فایل موجود در دایرکتوری{page_badge}**\n"
        f"📍 مسیر فعلی:\n`{browse_dir}`\n\n"
        f"📋 **لیست پوشه‌ها و فیلم‌های این صفحه:**\n{details_block}\n\n"
        "روی پوشه کلیک کنید تا باز شود، یا روی فیلم (`🎬`) کلیک کنید تا ترک‌های زیرنویس آن نمایش داده شود:"
    )

    await call.message.edit_text(
        msg_text[:4000],
        reply_markup=local_extract_browser_kb(folders, videos, is_root, page=page),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "extmode:local")
async def cb_extmode_local_start(call: CallbackQuery, state: FSMContext):
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await _render_local_extract_browser(call, state, workspace, page=0)


@router.callback_query(DownloadStates.browsing_local_for_sub_extract, F.data.startswith("extnav:page:"))
async def cb_extnav_change_page(call: CallbackQuery, state: FSMContext):
    page = int(call.data.split(":")[2])
    data = await state.get_data()
    curr = Path(data.get("ext_browse_dir", cfg.get("paths", "workspace_dir"))).resolve()
    await _render_local_extract_browser(call, state, curr, page=page)


@router.callback_query(DownloadStates.browsing_local_for_sub_extract, F.data.startswith("extnav:dir:"))
async def cb_extnav_open_dir(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    folders = data.get("ext_dir_folders", [])
    if idx < len(folders):
        await _render_local_extract_browser(call, state, Path(folders[idx]), page=0)


@router.callback_query(DownloadStates.browsing_local_for_sub_extract, F.data == "extnav:up")
async def cb_extnav_up(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr = Path(data.get("ext_browse_dir", cfg.get("paths", "workspace_dir"))).resolve()
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    parent = curr.parent if curr != workspace else workspace
    await _render_local_extract_browser(call, state, parent, page=0)


@router.callback_query(DownloadStates.browsing_local_for_sub_extract, F.data.startswith("extnav:vid:"))
async def cb_extnav_select_video(call: CallbackQuery, state: FSMContext):
    idx = int(call.data.split(":")[2])
    data = await state.get_data()
    videos = data.get("ext_dir_videos", [])
    if idx >= len(videos):
        return await call.answer("⚠️ فایل یافت نشد.", show_alert=True)

    video_path = Path(videos[idx]).resolve()
    tracks = await MKVService.list_subtitle_tracks(video_path)
    if not tracks:
        return await call.answer("❌ هیچ ترک زیرنویسی داخل این فایل ویدئویی وجود ندارد!", show_alert=True)

    await state.update_data(selected_video=str(video_path))

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"📥 استخراج یکجای تمام زیرنویس‌ها ({len(tracks)} ترک)",
            callback_data="extall_local"
        )
    )
    for t in tracks:
        kb.row(
            InlineKeyboardButton(
                text=f"📤 Track #{t['id']} | {t['language']} | {t['track_name']} ({t['codec']})",
                callback_data=f"exttrack_local:{t['id']}:{t['codec']}"
            )
        )
    kb.row(
        InlineKeyboardButton(
            text="🔙 بازگشت به پوشه",
            callback_data="extnav:back_to_dir"
        )
    )

    await call.message.edit_text(
        f"🎬 **فایل انتخاب شده:**\n`{video_path.name}`\n\n"
        f"✅ تعداد **`{len(tracks)}` ترک زیرنویس** در این فیلم پیدا شد.\n"
        "می‌توانید همه را یکجا استخراج کنید و یا ترک مورد نظر را انتخاب نمایید:",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "extnav:back_to_dir")
async def cb_extnav_back_to_dir(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    curr = Path(data.get("ext_browse_dir", cfg.get("paths", "workspace_dir")))
    await _render_local_extract_browser(call, state, curr, page=data.get("ext_browse_page", 0))


@router.callback_query(F.data.startswith("exttrack_local:"))
async def cb_extract_single_local_track(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    track_id = int(parts[1])
    codec_lower = parts[2].lower() if len(parts) > 2 else "srt"

    data = await state.get_data()
    video_path = Path(data["selected_video"]).resolve()

    sub_dir = (video_path.parent / "srt") if (video_path.parent / "srt").is_dir() else video_path.parent
    ext = ".ass" if ("ass" in codec_lower or "ssa" in codec_lower) else (".sup" if "pgs" in codec_lower else ".srt")
    out_sub = sub_dir / f"{video_path.stem}_Track{track_id}{ext}"

    await call.message.edit_text(
        f"⏳ در حال استخراج زیرنویس `Track #{track_id}` از:\n`{video_path.name}`...",
        parse_mode="Markdown"
    )
    await MKVService.extract_subtitle_track(video_path, track_id, out_sub)

    await call.message.answer_document(
        FSInputFile(out_sub),
        caption=(
            f"✅ زیرنویس استخراج شد!\n"
            f"🎬 فیلم: `{video_path.name}`\n"
            f"📄 فایل ذخیره شده در سرور:\n`{out_sub}`"
        ),
        parse_mode="Markdown"
    )
    curr = Path(data.get("ext_browse_dir", video_path.parent))
    await _render_local_extract_browser(call, state, curr, page=data.get("ext_browse_page", 0))


@router.callback_query(F.data == "extall_local")
async def cb_extract_all_local_tracks(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    video_path = Path(data["selected_video"]).resolve()
    sub_dir = (video_path.parent / "srt") if (video_path.parent / "srt").is_dir() else video_path.parent

    await call.message.edit_text(
        f"⏳ در حال استخراج تمامی زیرنویس‌های:\n`{video_path.name}`...",
        parse_mode="Markdown"
    )
    extracted_files = await MKVService.extract_all_subtitles(video_path, sub_dir)

    if not extracted_files:
        return await call.answer("❌ هیچ زیرنویسی استخراج نشد.", show_alert=True)

    for sub_p in extracted_files:
        await call.message.answer_document(
            FSInputFile(sub_p),
            caption=f"📤 زیرنویس استخراج شده:\n`{sub_p.name}`\n📂 مسیر در سرور: `{sub_p.parent}`",
            parse_mode="Markdown"
        )

    curr = Path(data.get("ext_browse_dir", video_path.parent))
    await _render_local_extract_browser(call, state, curr, page=data.get("ext_browse_page", 0))


async def _download_and_extract_subs_job(
    bot: Bot,
    chat_id: int,
    target_link: str,
    temp_dir: Path,
    progress_callback=None,
    *,
    download_video=None,
    archive_links=None,
) -> list[str]:
    set_download_work_dir(temp_dir)
    try:
        download = download_video or DownloaderService.download
        if archive_links:
            await download_parts(archive_links, temp_dir, download, progress_callback)
        else:
            await download(target_link, temp_dir, progress_callback=progress_callback)
        await asyncio.to_thread(extract_downloads, temp_dir, progress_callback)
        videos = DownloaderService.find_video_files(temp_dir)
        if not videos:
            raise FileNotFoundError("هیچ فایل ویدئویی پس از دانلود یافت نشد.")

        video_file = videos[0]
        set_download_work_dir(None)
        set_download_file_name(video_file.name)
        if progress_callback:
            progress_callback(f"در حال استخراج زیرنویس‌ها از {video_file.name}...")

        subs_dir = temp_dir / "extracted_subs"
        extracted = await MKVService.extract_all_subtitles(video_file, subs_dir, progress_callback=progress_callback)

        if not extracted:
            await bot.send_message(
                chat_id,
                f"⚠️ فایل {video_file.name} دانلود شد، اما هیچ ترک زیرنویسی داخل آن پیدا نشد.",
            )
            return []

        for sub_p in extracted:
            await bot.send_document(
                chat_id,
                FSInputFile(sub_p),
                caption=f"📤 زیرنویس استخراج شده از\n{video_file.name}\n📄 {sub_p.name}",
            )

        if progress_callback:
            progress_callback("در حال پاکسازی پوشه موقت SubExtract...")
        return [sub_p.name for sub_p in extracted]

    finally:
        set_download_work_dir(None)
        try:
            if temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


async def _monitor_subtitle_job(bot, chat_id, site_key, post_url, season, episode, count=1, progress_callback=None):
    try:
        if progress_callback:
            progress_callback("در حال بررسی حجم نسخه‌های سافت‌ساب در سایت...")
        videos, download = await monitor_service.resolve_subtitle_downloads(
            site_key, post_url, season, episode, count,
        )
        results = []
        failed = []
        for index, (number, video) in enumerate(videos.items(), 1):
            if video is None:
                failed.append(number)
                continue
            label = f"S{video.season:02}E{number:02} • " if number else ""
            if count > 1:
                label = f"{index}/{len(videos)} • {label}"

            def report(message, prefix=label):
                progress_callback(prefix + message)

            if progress_callback:
                report(f"{video.size / 1024 ** 2:.0f} MB • شروع دانلود")
            try:
                temp_dir = Path(tempfile.mkdtemp(prefix="SubExtract_", dir=cfg.data_dir))
                files = await _download_and_extract_subs_job(
                    bot, chat_id, video.url, temp_dir, report if progress_callback else None,
                    download_video=download,
                )
            except SubtitleAccessRequired:
                raise
            except Exception:
                if count == 1:
                    raise
                logging.exception("Subtitle extraction failed for %s %s", site_key, label)
                files = []
            if not files:
                failed.append(number)
            results.extend(files)
        if count > 1:
            summary = f"از {len(videos)} قسمت این فصل، زیرنویس {len(videos) - len(failed)} قسمت ارسال شد."
            if failed:
                summary += "\nقسمت‌های بدون خروجی: " + "، ".join(map(str, failed[:50]))
                if len(failed) > 50:
                    summary += " …"
            if not results:
                raise RuntimeError(summary)
            await bot.send_message(chat_id, summary)
        return results
    except SubtitleAccessRequired as exc:
        keyboard = InlineKeyboardBuilder()
        if exc.purchase_url != exc.url and monitor_service.is_subtitle_site_url(site_key, exc.url):
            keyboard.row(InlineKeyboardButton(text="🌐 باز کردن صفحه دسترسی", url=exc.url))
        if monitor_service.is_subtitle_site_url(site_key, exc.purchase_url):
            keyboard.row(InlineKeyboardButton(text="💳 صفحه اشتراک سایت", url=exc.purchase_url))
        try:
            opened = await monitor_service.open_subtitle_access(site_key, exc.url)
        except Exception:
            logging.warning("Could not open monitor subtitle access page for %s", site_key)
            opened = False
        access_hint = (
            "صفحه در مرورگر ربات باز شد. پس از فعال شدن دسترسی، دوباره دکمه استخراج را بزنید."
            if opened else "برای باز کردن مرورگر ربات از /monitor_browser استفاده کنید و دوباره دکمه استخراج را بزنید."
        )
        markup = keyboard.as_markup()
        await bot.send_message(
            chat_id, f"🔒 {exc}\n{access_hint}", reply_markup=markup if markup.inline_keyboard else None,
        )
        raise
    except Exception as exc:
        detail = str(exc) if isinstance(exc, (RuntimeError, FileNotFoundError)) else "جزئیات در لاگ ربات ثبت شد."
        await bot.send_message(chat_id, f"❌ استخراج خودکار زیرنویس انجام نشد.\n{detail[:300]}")
        raise


@router.callback_query(F.data.startswith("mon:sub:"))
@router.callback_query(F.data.startswith("mon:subpick:"))
async def cb_monitor_extract_subtitles(call: CallbackQuery):
    if not is_admin(call.from_user.id) or not isinstance(call.message, Message):
        return await call.answer("این عملیات در دسترس نیست.", show_alert=True)
    parts = call.data.split(":")
    picking = parts[1] == "subpick"
    if len(parts) not in (5, 6) or (picking and len(parts) != 6) or any(
        not re.fullmatch(r"[0-9]{1,4}", value) for value in parts[3:]
    ):
        return await call.answer("درخواست استخراج نامعتبر است.", show_alert=True)
    site_key = parts[2]
    season, episode = map(int, parts[3:5])
    markup = call.message.reply_markup
    post_url = ""
    if markup:
        post_url = next((button.url for row in markup.inline_keyboard for button in row if button.url), "")
    if not monitor_service.is_subtitle_site_url(site_key, post_url):
        return await call.answer("لینک این اعلان معتبر نیست. از یک اعلان تازه استفاده کنید.", show_alert=True)

    count = int(parts[5]) if len(parts) == 6 else 1
    if len(parts) == 6 and (
        not is_series_url(post_url) or not (2 <= count <= (episode or 9999) or (picking and count == 0))
    ):
        return await call.answer("تعداد قسمت‌ها معتبر نیست.", show_alert=True)
    if picking:
        await call.answer("تعداد قسمت‌های آخر همین فصل را انتخاب کنید." if count else None)
        return await call.message.edit_reply_markup(
            reply_markup=monitor_service.subtitle_keyboard(site_key, post_url, season, episode, count),
        )

    args = (call.bot, call.message.chat.id, site_key, post_url, season, episode, count)
    if any(
        task.func is _monitor_subtitle_job and task.args == args and not task.is_finished
        for task in queue_engine.tasks.values()
    ):
        return await call.answer("استخراج این عنوان در صف است یا در حال اجراست.")
    site_name = monitor_service.DEFAULT_SITES[site_key]["title"]
    if count > 1:
        site_name += f" • {count} قسمت آخر"
    task = await queue_engine.add_task(
        "download", f"استخراج خودکار زیرنویس {site_name}", _monitor_subtitle_job, *args,
        notify_completion=False,
    )
    await call.answer(f"استخراج زیرنویس در صف قرار گرفت ({task.task_id}).")
    if count > 1:
        await call.message.edit_reply_markup(
            reply_markup=monitor_service.subtitle_keyboard(site_key, post_url, season, episode),
        )


@router.callback_query(F.data == "extmode:link")
async def cb_extmode_link_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(DownloadStates.waiting_link_for_sub_extract)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🔙 بازگشت", callback_data="menu:link_extract_sub"))
    await call.message.edit_text(
        "📤 **دانلود فیلم و استخراج خودکار زیرنویس (تکی و Batch)**\n\n"
        "یک یا چند لینک فیلم (مستقیم، Magnet، Mega، GDrive) را با یک خط فاصله ارسال کنید.\n"
        "ربات فیلم‌ها را دانلود کرده، زیرنویس‌هایشان را در چت می‌فرستد و پوشه موقت `SubExtract` را خودکار پاک می‌کند:",
        reply_markup=kb.as_markup(),
        parse_mode="Markdown"
    )


@router.message(DownloadStates.waiting_link_for_sub_extract)
async def handle_link_for_sub_extract(message: Message, state: FSMContext):
    targets: list[str] = []
    if message.document and message.document.file_name and message.document.file_name.lower().endswith(".torrent"):
        t_path = await _save_torrent(message)
        targets = [str(t_path.resolve())]
    elif message.text:
        targets = _extract_batch_links(message.text)

    if not targets:
        return await message.answer("⚠️ لطفاً حداقل یک لینک معتبر یا فایل `.torrent` ارسال کنید:")

    task_ids = []
    for links in download_groups(targets):
        job_uid = str(uuid.uuid4())[:6]
        temp_dir = cfg.data_dir / f"SubExtract_{job_uid}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        task = await queue_engine.add_task(
            "download",
            f"دانلود + استخراج زیرنویس ({job_uid})",
            _download_and_extract_subs_job,
            message.bot,
            message.chat.id,
            links[0],
            temp_dir,
            archive_links=links if len(links) > 1 else None,
        )
        task_ids.append(task.task_id)

    await state.clear()
    ids_str = ", ".join([f"`{tid}`" for tid in task_ids])
    await message.answer(
        f"✅ تعداد **`{len(task_ids)}` تسک استخراج زیرنویس** در صف قرار گرفت! ({ids_str})\n"
        "به محض اتمام دانلود هر کدام، زیرنویس‌ها ارسال شده و پوشه موقت حذف می‌گردد.",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )


async def _show_link_purpose_prompt(
    message: Message,
    targets: list[str],
):
    token = uuid.uuid4().hex[:8]
    PENDING_LINK_ACTIONS[token] = {
        "targets": list(targets),
        "reference": targets[0] if targets else "",
    }
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="⬇️ دانلود فیلم / سریال",
            callback_data=f"lnk:purpose:{token}:download",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="📤 استخراج زیرنویس از فایل ویدئویی",
            callback_data=f"lnk:purpose:{token}:extract",
        )
    )
    content = (
        f"<h2>{len(targets)} لینک دریافت شد</h2>"
        "<p><b>دانلود</b> · پوشه‌های پیشنهادی را بر اساس نام فیلم یا سریال ببینید و مقصد را انتخاب کنید.</p>"
        "<p><b>استخراج زیرنویس</b> · ربات ویدئو را دانلود می‌کند و زیرنویس‌های داخل آن را همین‌جا می‌فرستد.</p>"
    )
    await RichPanel().show(message, content, kb.as_markup())


@router.callback_query(F.data.startswith("lnk:purpose:"))
async def cb_link_purpose(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    if len(parts) != 4:
        return await call.answer("درخواست نامعتبر است.", show_alert=True)

    token, purpose = parts[2], parts[3]
    info = PENDING_LINK_ACTIONS.get(token)
    if not info:
        return await call.answer("این درخواست منقضی شده است؛ لینک را دوباره ارسال کنید.", show_alert=True)

    targets = list(info.get("targets", []))
    if not targets:
        PENDING_LINK_ACTIONS.pop(token, None)
        return await call.answer("لینکی برای پردازش ثبت نشده است.", show_alert=True)

    await state.clear()

    if purpose == "extract":
        PENDING_LINK_ACTIONS.pop(token, None)
        task_ids = []
        for links in download_groups(targets):
            job_uid = uuid.uuid4().hex[:6]
            temp_dir = cfg.data_dir / f"SubExtract_{job_uid}"
            temp_dir.mkdir(parents=True, exist_ok=True)
            task = await queue_engine.add_task(
                "download",
                f"دانلود + استخراج زیرنویس ({job_uid})",
                _download_and_extract_subs_job,
                call.bot,
                call.message.chat.id,
                links[0],
                temp_dir,
                archive_links=links if len(links) > 1 else None,
            )
            task_ids.append(task.task_id)

        ids = ", ".join(f"<code>{html.escape(str(tid))}</code>" for tid in task_ids)
        await call.message.edit_text(
            f"📤 تعداد <b>{len(task_ids)}</b> عملیات دانلود و استخراج زیرنویس در صف قرار گرفت.\n"
            f"شناسه‌ها: {ids}",
            parse_mode="HTML",
        )
        return await call.answer("در صف قرار گرفت.")

    if purpose != "download":
        return await call.answer("نوع عملیات نامعتبر است.", show_alert=True)

    wait_msg = await call.message.edit_text(
        "🔎 در حال جستجوی عنوان لینک در پوشه‌های Workspace و سرور مقصد..."
    )
    candidates = []
    query = ""
    try:
        query = AutomationService.extract_media_title_query(info.get("reference", ""))
        candidates = await AutomationService.search_media_destination_candidates(
            info.get("reference", ""),
            limit=7,
        )
    except Exception as exc:
        logging.exception("Destination suggestion search failed")
        await wait_msg.edit_text(
            f"⚠️ جستجوی پیشنهادها انجام نشد: <code>{html.escape(str(exc)[:250])}</code>\n"
            "می‌توانید مقصد را دستی انتخاب کنید.",
            parse_mode="HTML",
        )

    PENDING_LINK_ACTIONS[token]["candidates"] = candidates
    kb = InlineKeyboardBuilder()

    if candidates:
        lines = [
            f"<b>{idx + 1}.</b> {html.escape(item['label'])} "
            f"— <code>{html.escape(item['category'])}</code> "
            f"({'محلی' if item.get('exists_local') else 'فقط در سرور'})"
            for idx, item in enumerate(candidates)
        ]
        for idx, item in enumerate(candidates):
            kb.row(
                InlineKeyboardButton(
                    text=f"📁 {item['label'][:42]}",
                    callback_data=f"lnk:candidate:{token}:{idx}",
                )
            )
        body = (
            f"🔎 عنوان استخراج‌شده: <b>{html.escape(query or 'قابل تشخیص نبود')}</b>\n\n"
            "پوشه‌های پیشنهادی؛ مقصد مناسب را انتخاب کنید:\n"
            + "\n".join(lines)
        )
    else:
        body = (
            f"🔎 عنوان استخراج‌شده: <b>{html.escape(query or 'قابل تشخیص نبود')}</b>\n\n"
            "پوشهٔ مطمئنی در Workspace یا فهرست پوشه‌های سرور پیدا نشد. "
            "می‌توانید مقصد را به‌صورت دستی از Workspace انتخاب کنید."
        )

    kb.row(
        InlineKeyboardButton(
            text="📂 انتخاب دستی مقصد",
            callback_data=f"lnk:manual:{token}",
        )
    )
    kb.row(InlineKeyboardButton(text="❌ لغو", callback_data=f"lnk:cancel:{token}"))
    await wait_msg.edit_text(
        body[:3900],
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("lnk:candidate:"))
async def cb_link_candidate_selected(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    if len(parts) != 4:
        return await call.answer("درخواست نامعتبر است.", show_alert=True)
    token, idx_text = parts[2], parts[3]
    info = PENDING_LINK_ACTIONS.get(token)
    if not info:
        return await call.answer("این پیشنهاد منقضی شده است.", show_alert=True)

    try:
        candidate = info.get("candidates", [])[int(idx_text)]
    except (IndexError, ValueError, TypeError):
        return await call.answer("پوشهٔ انتخاب‌شده معتبر نیست.", show_alert=True)

    info["selected_dir"] = candidate["path"]
    info["selected_label"] = candidate["label"]
    chosen_dir = Path(candidate["path"]).resolve()
    category = str(candidate.get("category", "")).strip()
    reference = str(info.get("reference", "") or "")
    episode_tag = (
        candidate.get("episode_tag")
        or AutomationService.extract_episode_tag(reference)
        or ""
    )

    # انتخاب یک پیشنهاد Series/Anime، عنوان را تأیید می‌کند؛
    # برای جلوگیری از دانلود در ریشه عنوان، ساختار فصل باید ابتدا آماده شود.
    if category in ("Series", "Anime"):
        if not AutomationService.SEASON_DIR_REGEX.match(chosen_dir.name):
            if episode_tag:
                season_name = f"S{int(episode_tag[1:3]):02d}"
                chosen_dir = chosen_dir / season_name

        chosen_dir.mkdir(parents=True, exist_ok=True)
        await call.answer("عنوان تأیید شد؛ ساختار فصل از سرور بررسی و همگام می‌شود.")

        if AutomationService.SEASON_DIR_REGEX.match(chosen_dir.name):
            await AutomationService.create_season_structure_from_server(
                chosen_dir,
                category=category,
            )
            # مرورگر در ریشه فصل باز می‌شود؛ کیفیت دانلود را کاربر انتخاب می‌کند.
            await state.update_data(
                pending_direct_targets=list(info.get("targets", [])), telegram_video_id=None,
                dl_smart_series_title=candidate.get("name", chosen_dir.parent.name),
                dl_smart_season=chosen_dir.name,
                dl_smart_season_dir=str(chosen_dir),
            )
            PENDING_LINK_ACTIONS.pop(token, None)
            await _render_download_folder_browser(
                call,
                state,
                chosen_dir,
                page=0,
            )
            return

        # اگر شماره فصل از لینک قابل تشخیص نبود و سرور هم فصلی را پیشنهاد نکرد،
        # کاربر باید از داخل پوشه سریال، فصل مناسب را انتخاب کند.
        await state.update_data(
            pending_direct_targets=list(info.get("targets", [])), telegram_video_id=None,
            dl_smart_series_title=candidate.get("name", chosen_dir.name),
        )
        PENDING_LINK_ACTIONS.pop(token, None)
        await _render_download_folder_browser(call, state, chosen_dir, page=0)
        return

    # برای فیلم سینمایی، همان مسیر عنوان مقصد مستقیم است.
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="⬇️ شروع دانلود در این پوشه",
            callback_data=f"lnk:start:{token}",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="📂 انتخاب دستی پوشه دیگر",
            callback_data=f"lnk:manual:{token}",
        )
    )
    kb.row(InlineKeyboardButton(text="🔙 بازگشت به پیشنهادها", callback_data=f"lnk:purpose:{token}:download"))
    await call.message.edit_text(
        f"✅ مقصد انتخاب‌شده: <b>{html.escape(candidate['label'])}</b>\n"
        f"📂 مسیر محلی: <code>{html.escape(str(chosen_dir))}</code>\n"
        f"☁️ مسیر متناظر سرور: <code>{html.escape(candidate['remote_path'])}</code>\n\n"
        "با تأیید زیر دانلود شروع می‌شود.",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("lnk:start:"))
async def cb_link_start_download(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    info = PENDING_LINK_ACTIONS.pop(token, None)
    if not info or not info.get("selected_dir"):
        return await call.answer("اطلاعات مقصد منقضی شده است.", show_alert=True)

    targets = list(info.get("targets", []))
    chosen_dir = Path(info["selected_dir"]).resolve()
    chosen_dir.mkdir(parents=True, exist_ok=True)
    task_ids = await _enqueue_batch_downloads(call.bot, call.message.chat.id, targets, chosen_dir)
    await state.clear()
    remote_eq = AutomationService.compute_server_remote_dir_for_local_path(chosen_dir)
    await call.message.edit_text(
        f"✅ تعداد <b>{len(task_ids)}</b> دانلود در صف قرار گرفت.\n"
        f"📂 مقصد: <code>{html.escape(str(chosen_dir))}</code>\n"
        f"☁️ مسیر سرور: <code>{html.escape(remote_eq)}</code>\n"
        f"🆔 {_download_receipt(task_ids)}",
        reply_markup=main_menu_kb(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("lnk:manual:"))
async def cb_link_manual_destination(call: CallbackQuery, state: FSMContext):
    token = call.data.split(":")[2]
    info = PENDING_LINK_ACTIONS.pop(token, None)
    if not info:
        return await call.answer("این درخواست منقضی شده است.", show_alert=True)

    await state.update_data(pending_direct_targets=list(info.get("targets", [])), telegram_video_id=None)
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await _render_download_folder_browser(call, state, workspace, page=0)


@router.callback_query(F.data.startswith("lnk:cancel:"))
async def cb_link_cancel(call: CallbackQuery):
    token = call.data.split(":")[2]
    PENDING_LINK_ACTIONS.pop(token, None)
    await call.message.edit_text("⏭ عملیات لینک لغو شد.", reply_markup=main_menu_kb())


@router.message(StateFilter(None), F.video | F.document.file_name.regexp(r"(?i)\.(?:mkv|mp4|avi|mov|wmv|m4v|ts|webm)$"))
async def receive_manual_video(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    media = message.video or message.document
    filename = Path(media.file_name or "").name
    if (not filename or re.search(r'[<>:"/\\|?*\x00-\x1f]', filename)
            or Path(filename).is_reserved() or Path(filename).suffix.lower() not in DownloaderService.VIDEO_EXTENSIONS):
        await message.answer("ویدئو را با نام فایل اصلی و پسوند ویدئو بفرستید تا قسمت و کیفیت قابل شناسایی باشد.")
        return
    await state.update_data(pending_direct_targets=[filename], telegram_video_id=media.file_id)
    workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
    await _render_download_folder_browser(message, state, workspace, page=0)


@router.message(StateFilter(None), F.document.file_name.regexp(r"(?i)\.torrent$"))
async def receive_download_torrent(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if message.document.file_name and message.document.file_name.lower().endswith(".torrent"):
        t_path = await _save_torrent(message)

        await state.update_data(pending_direct_targets=[str(t_path.resolve())], telegram_video_id=None)
        workspace = Path(cfg.get("paths", "workspace_dir")).resolve()
        await _render_download_folder_browser(message, state, workspace, page=0)


@router.message(StateFilter(None), F.text.regexp(r"(magnet:\?xt=|https?://|https\\://(?:" + "|".join(map(re.escape, sorted(HAIRMOVA_HOSTS))) + r")/)"))
async def catch_direct_links_in_chat(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    targets = _extract_batch_links(message.text or "")
    if not targets:
        return
    await _route_link_input(message, state, targets)
