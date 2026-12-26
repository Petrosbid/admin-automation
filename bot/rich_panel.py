"""Telegram Rich HTML panels with a conventional keyboard for older Bot API servers."""
import logging
from html import escape
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage, Message
from bs4 import BeautifulSoup

from bot.keyboards import smart_middle_truncate


def code(value: object, limit: int = 256) -> str:
    return f"<code>{escape(smart_middle_truncate(str(value), limit))}</code>"


def location(path: Path, root: Path) -> str:
    parts = path.relative_to(root).parts if path.is_relative_to(root) else path.parts
    trail = " / ".join(parts[-3:]) or root.name
    return (
        f"<details><summary>📂 {code(trail, 72)}</summary>"
        f"<p>مسیر کامل<br>{code(path, 512)}</p></details>"
    )


def _plain_text(content: str) -> str:
    doc = BeautifulSoup(content, "html.parser")
    for row in doc.find_all("tg-button-row"):
        row.decompose()
    for cell in doc.find_all(["td", "th"]):
        cell.insert_after("  ")
    for block in doc.find_all(["h2", "h3", "p", "summary", "tr", "br", "footer", "hr"]):
        block.insert_after("\n")
    return doc.get_text().strip()[:4096]


class RichPanel:
    def __init__(self):
        self._fallback_rows: list[list[InlineKeyboardButton]] = []

    def button(self, label: str, data: str, style: str = "link", *, context: str = "") -> str:
        # Retain the task identifier on detached buttons in the plain-text fallback.
        self._fallback_rows.append([InlineKeyboardButton(text=context + label, callback_data=data)])
        return (
            f'<tg-button type="callback_data" style="{style}" data="{escape(data)}">'
            f'{escape(label)}</tg-button>'
        )

    async def show(self, target: Message | CallbackQuery, content: str, keyboard: InlineKeyboardMarkup):
        edit = isinstance(target, CallbackQuery)
        message = target.message if edit else target
        rich = InputRichMessage(html=content, is_rtl=True, skip_entity_detection=True)
        try:
            if edit:
                return await message.edit_text(rich_message=rich, parse_mode=None, reply_markup=keyboard)
            return await message.answer_rich(rich, reply_markup=keyboard)
        except (TelegramBadRequest, TelegramNotFound) as exc:
            reason = str(exc).lower()
            if edit and "message is not modified" in reason:
                return
            if edit and ("message to edit not found" in reason or "message can't be edited" in reason):
                raise
            logging.warning("Rich panel rejected, retrying with a standard keyboard (%s)", type(exc).__name__)

        markup = InlineKeyboardMarkup(inline_keyboard=self._fallback_rows + keyboard.inline_keyboard)
        send = message.edit_text if edit else message.answer
        try:
            return await send(_plain_text(content), parse_mode=None, reply_markup=markup)
        except TelegramBadRequest as exc:
            if not edit or "message is not modified" not in str(exc).lower():
                raise
