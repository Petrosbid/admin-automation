import html
from urllib.parse import urlsplit
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config_loader import cfg
from services.monitor_service import monitor_service

router = Router()

SECTION_LABELS = {
    "branding": "🏷 تگ سایت و نام ترک‌ها (Branding)",
    "subtitle_style": "🎨 استایل، فونت و رنگ زیرنویس",
    "subtitle_sync": "🔄 تنظیمات سینک خودکار زیرنویس",
    "concurrency": "⚡ تعداد پردازش همزمان (HandBrake / MKV)",
    "ftp": "☁️ تنظیمات سرور FTP",
    "cuteftp": "☁️ مشخصات سرور دانلود و CuteFTP",
    "qbittorrent": "🧲 تنظیمات qBittorrent WebUI",
    "proxy": "🌐 تنظیمات پروکسی (SOCKS5 / HTTP)",
    "monitor": "📡 تنظیمات مانیتورینگ ۵ دقیقه‌ای سایت‌ها",
    "paths": "📂 مسیر فایل‌های اجرایی و پوشه‌ها",
}


class SettingsStates(StatesGroup):
    waiting_new_value = State()
    waiting_new_site_url = State()


PRIVATE_SETTING_KEYS = {"bot_token", "password", "username", "admin_ids"}


def _is_private_setting(key: str) -> bool:
    return str(key).casefold() in PRIVATE_SETTING_KEYS


def _sections_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for sec_key, label in SECTION_LABELS.items():
        if sec_key in cfg.data:
            builder.row(InlineKeyboardButton(text=label, callback_data=f"cfgsec:{sec_key}"))
    builder.row(InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="menu:home"))
    return builder.as_markup()


def _editable_values(section: str) -> dict:
    values = cfg.get(section)
    if section not in SECTION_LABELS or not isinstance(values, dict):
        return {}
    return {k: v for k, v in values.items() if not _is_private_setting(k)
            and not isinstance(v, (dict, list))}


def _display_value(section: str, key: str, value) -> str:
    if section == "proxy" and key == "url" and value:
        return "تنظیم شده"
    if isinstance(value, bool):
        return "فعال" if value else "غیرفعال"
    return str(value) if value is not None else "—"


def _section_keys_kb(section: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for key, value in _editable_values(section).items():
        preview = _display_value(section, key, value)[:32]
        builder.row(InlineKeyboardButton(text=f"{key} · {preview}", callback_data=f"cfgkey:{section}:{key}"))
    if section == "monitor":
        for key, site in monitor_service.get_all_sites_config().items():
            status = "🟢" if site["enabled"] else "⚪"
            builder.row(
                InlineKeyboardButton(text=f"{status} {site['title']}", callback_data=f"monsite:toggle:{key}"),
                InlineKeyboardButton(text="ویرایش آدرس", callback_data=f"monsite:url:{key}"),
            )
        builder.row(InlineKeyboardButton(text="📡 پایش سایت‌ها", callback_data="menu:monitor"))
    builder.row(InlineKeyboardButton(text="بازگشت به تنظیمات", callback_data="menu:settings"))
    return builder.as_markup()


SETTINGS_HOME = "⚙️ <b>تنظیمات</b>\n\nبخش موردنظر را انتخاب کنید. اطلاعات ورود از فایل محلی <code>.env</code> خوانده می‌شود."


@router.message(Command("settings"))
async def cmd_settings(message: Message, state: FSMContext):
    await state.clear()
    cfg.reload()
    await message.answer(SETTINGS_HOME, reply_markup=_sections_kb(), parse_mode="HTML")


@router.callback_query(F.data == "menu:settings")
async def cb_settings_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    cfg.reload()
    await call.answer()
    await call.message.edit_text(SETTINGS_HOME, reply_markup=_sections_kb(), parse_mode="HTML")


async def _render_section(message: Message, section: str):
    lines = [f"<b>{html.escape(SECTION_LABELS[section])}</b>"]
    if section == "monitor":
        for site in monitor_service.get_all_sites_config().values():
            lines.append(f"{html.escape(site['title'])} · <code>{html.escape(site['url'][:180])}</code>")
    lines.append("برای ویرایش مقدار یا تغییر وضعیت، گزینهٔ مربوط را انتخاب کنید.")
    await message.edit_text("\n\n".join(lines), reply_markup=_section_keys_kb(section), parse_mode="HTML")


@router.callback_query(F.data.startswith("cfgsec:"))
async def cb_open_config_section(call: CallbackQuery, state: FSMContext):
    section = call.data.split(":", 1)[1]
    if section not in SECTION_LABELS:
        return await call.answer("این بخش در دسترس نیست.")
    await state.clear()
    await call.answer()
    await _render_section(call.message, section)


@router.callback_query(F.data.startswith("monsite:"))
async def cb_monitor_site(call: CallbackQuery, state: FSMContext):
    _, action, key = call.data.split(":", 2)
    site = monitor_service.get_all_sites_config().get(key)
    if not site:
        return await call.answer("سایت پیدا نشد.")
    await state.clear()
    if action == "toggle":
        enabled = monitor_service.toggle_site_enabled(key)
        await call.answer("پایش فعال شد." if enabled else "پایش غیرفعال شد.")
        return await _render_section(call.message, "monitor")
    if action != "url":
        return await call.answer()
    await state.update_data(edit_site_key=key)
    await state.set_state(SettingsStates.waiting_new_site_url)
    await call.answer()
    await _prompt_value(call.message, site["title"], site["url"], "monitor")


async def _prompt_value(message: Message, title: str, value: str, section: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="انصراف", callback_data=f"cfgsec:{section}")
    await message.edit_text(
        f"<b>{html.escape(title)}</b>\nمقدار فعلی  <code>{html.escape(value)}</code>\n\nمقدار جدید را بفرستید.",
        reply_markup=kb.as_markup(), parse_mode="HTML",
    )


@router.message(SettingsStates.waiting_new_site_url)
async def handle_new_site_url(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    url = raw if "://" in raw else "https://" + raw
    try:
        parts = urlsplit(url)
        valid = parts.scheme in {"http", "https"} and parts.hostname and "." in parts.hostname and not any(c.isspace() for c in url)
        if parts.port == 0:
            valid = False
    except ValueError:
        valid = False
    if not valid:
        return await message.answer("آدرس کامل سایت را وارد کنید.")
    data = await state.get_data()
    monitor_service.set_site_url(data["edit_site_key"], url)
    await state.clear()
    await message.answer("آدرس سایت ذخیره شد.", reply_markup=_section_keys_kb("monitor"))


@router.callback_query(F.data.startswith("cfgkey:"))
async def cb_edit_config_key(call: CallbackQuery, state: FSMContext):
    _, section, key = call.data.split(":", 2)
    values = _editable_values(section)
    if key not in values:
        return await call.answer("این گزینه در پنل قابل ویرایش نیست.", show_alert=True)
    await state.clear()
    current = values[key]
    if isinstance(current, bool):
        cfg.set_value(section, key, not current)
        await call.answer("تغییر ذخیره شد.")
        return await _render_section(call.message, section)
    await state.update_data(cfg_section=section, cfg_key=key)
    await state.set_state(SettingsStates.waiting_new_value)
    await call.answer()
    await _prompt_value(call.message, key, _display_value(section, key, current), section)


@router.message(SettingsStates.waiting_new_value)
async def handle_new_config_value(message: Message, state: FSMContext):
    data = await state.get_data()
    section, key = data["cfg_section"], data["cfg_key"]
    values = _editable_values(section)
    if key not in values or isinstance(values[key], bool):
        await state.clear()
        return await message.answer("تنظیمات تغییر کرده است. گزینه را دوباره انتخاب کنید.", reply_markup=_sections_kb())
    if not message.text:
        return await message.answer("مقدار جدید را به صورت متن بفرستید.")
    value = message.text.strip()
    current = values[key]
    if isinstance(current, (int, float)):
        try:
            value = type(current)(value)
        except ValueError:
            return await message.answer("لطفاً یک عدد معتبر وارد کنید.")
        if section == "concurrency" and value < 1:
            return await message.answer("تعداد پردازش همزمان باید حداقل یک باشد.")
    cfg.set_value(section, key, value)
    await state.clear()
    await message.answer(f"تغییر {key} ذخیره شد.", reply_markup=_section_keys_kb(section))
