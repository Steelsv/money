from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional, Tuple

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.config import settings

logger = logging.getLogger(__name__)

# Verified monochrome iOS icons from https://emoji.wivvi.net (pack: tgiosicons)
# Mapping: role_key -> (custom_emoji_id, fallback_monochrome_unicode)
ICONS: Dict[str, Tuple[str, str]] = {
    # Core 20 roles
    "bell": ("6039486778597970865", "◆"),
    "briefcase": ("5938492039971737551", "›"),
    "money": ("5904462880941545555", "₽"),
    "company": ("5920332557466997677", "▪"),
    "globe": ("5776233299424843260", "○"),
    "grad": ("5938195768832692153", "◈"),
    "fire": ("5884428842780594914", "★"),
    "shield": ("6030445631921721471", "◇"),
    "link": ("6028171274939797252", "→"),
    "back": ("5960671702059848143", "‹"),
    "flag": ("6041923781696426657", "⚑"),
    "mute": ("6039569594157371705", "⊘"),
    "settings": ("6032742198179532882", "◈"),
    "search": ("6032850693348399258", "⌕"),
    "users": ("6032609071373226027", "≡"),
    "ban": ("5938215362473496448", "⊘"),
    "play": ("5773626993010546707", "▷"),
    "pause": ("5891184096192763888", "⏸"),
    "check": ("5774022692642492953", "✓"),
    "cross": ("5774077015388852135", "×"),
    # Additional UI roles from the same tgiosicons pack
    "collapse": ("5893316448670978477", "‹"),
    "folder": ("6039630677182254664", "≡"),
    "star": ("6034923938486684992", "★"),
    "clock": ("5983150113483134607", "◷"),
    "moon": ("5769143090103193926", "☾"),
    "tag": ("5886285355279193209", "•"),
    "stats": ("5936143551854285132", "≡"),
    "trash": ("6039522349517115015", "×"),
    "refresh": ("6030657343744644592", "↻"),
    "plus": ("5882207227997066107", "+"),
    "lock": ("6037249452824072506", "◇"),
    "warn": ("6030563507299160824", "!"),
    "empty_box": ("5884089033558070257", "○"),
    "channel": ("6021418126061605425", "→"),
}

_EMOJI_ID_TO_FALLBACK: Dict[str, str] = {
    emoji_id: fallback for emoji_id, fallback in ICONS.values() if emoji_id
}

_TG_EMOJI_TAG_RE = re.compile(r'<tg-emoji\s+emoji-id="[^"]+">(.*?)</tg-emoji>', re.DOTALL)
_CUSTOM_EMOJI_ERR_TOKENS = (
    "CUSTOM_EMOJI",
    "DOCUMENT_INVALID",
    "ICON_CUSTOM_EMOJI",
)


def _custom_enabled(use_custom: Optional[bool] = None) -> bool:
    if use_custom is not None:
        return bool(use_custom)
    return bool(getattr(settings, "CUSTOM_EMOJI_ENABLED", False))


def ico(key: str, *, use_custom: Optional[bool] = None) -> str:
    """Return <tg-emoji> tag when custom emoji is enabled, or clean Unicode fallback."""
    entry = ICONS.get(key)
    if not entry:
        return ""
    emoji_id, fallback = entry
    if _custom_enabled(use_custom) and emoji_id:
        return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'
    return fallback


def btn(
    text: str,
    icon_key: Optional[str] = None,
    *,
    use_custom: Optional[bool] = None,
    **kwargs: Any,
) -> InlineKeyboardButton:
    """Build InlineKeyboardButton with icon_custom_emoji_id or fallback prefix."""
    entry = ICONS.get(icon_key) if icon_key else None
    if entry:
        emoji_id, fallback = entry
        if _custom_enabled(use_custom) and emoji_id:
            return InlineKeyboardButton(
                text=text,
                icon_custom_emoji_id=emoji_id,
                **kwargs,
            )
        if fallback:
            label = text if text.startswith(fallback) else f"{fallback} {text}"
            return InlineKeyboardButton(text=label, **kwargs)
    return InlineKeyboardButton(text=text, **kwargs)


def is_custom_emoji_error(exc: Exception) -> bool:
    """Detect TelegramBadRequest errors caused by invalid or unsupported custom emoji."""
    if not isinstance(exc, TelegramBadRequest):
        return False
    msg = str(exc).upper()
    return any(tok in msg for tok in _CUSTOM_EMOJI_ERR_TOKENS)


def strip_custom_emoji_html(text: str) -> str:
    """Replace <tg-emoji emoji-id="...">fallback</tg-emoji> tags with their fallback text."""
    if not text:
        return text
    return _TG_EMOJI_TAG_RE.sub(r"\1", text)


def strip_custom_emoji_markup(
    reply_markup: Optional[InlineKeyboardMarkup],
) -> Optional[InlineKeyboardMarkup]:
    """Return a copy of InlineKeyboardMarkup without icon_custom_emoji_id (using fallback prefixes)."""
    if reply_markup is None or not isinstance(reply_markup, InlineKeyboardMarkup):
        return reply_markup
    new_rows = []
    for row in reply_markup.inline_keyboard:
        new_row = []
        for button in row:
            icon_id = getattr(button, "icon_custom_emoji_id", None)
            if icon_id:
                data = button.model_dump(exclude_none=True)
                data.pop("icon_custom_emoji_id", None)
                fallback = _EMOJI_ID_TO_FALLBACK.get(str(icon_id), "")
                if fallback and not str(data.get("text", "")).startswith(fallback):
                    data["text"] = f"{fallback} {data.get('text', '')}".strip()
                new_row.append(InlineKeyboardButton(**data))
            else:
                new_row.append(button)
        new_rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=new_rows)


async def safe_send_message(
    bot: Bot,
    chat_id: Any,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    **kwargs: Any,
) -> Any:
    """Send message with automatic fallback stripping custom emojis on TelegramBadRequest."""
    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            **kwargs,
        )
    except TelegramBadRequest as exc:
        if not is_custom_emoji_error(exc):
            raise
        logger.warning(f"[ui_icons] Custom emoji rejected on send_message ({exc}); retrying with fallback.")
        return await bot.send_message(
            chat_id=chat_id,
            text=strip_custom_emoji_html(text),
            reply_markup=strip_custom_emoji_markup(reply_markup),
            **kwargs,
        )


async def safe_answer(
    message: Message,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    **kwargs: Any,
) -> Any:
    """Reply via message.answer with automatic custom emoji fallback."""
    try:
        return await message.answer(text, reply_markup=reply_markup, **kwargs)
    except TelegramBadRequest as exc:
        if not is_custom_emoji_error(exc):
            raise
        logger.warning(f"[ui_icons] Custom emoji rejected on message.answer ({exc}); retrying with fallback.")
        return await message.answer(
            strip_custom_emoji_html(text),
            reply_markup=strip_custom_emoji_markup(reply_markup),
            **kwargs,
        )


async def safe_edit_text(
    message: Message,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    **kwargs: Any,
) -> Any:
    """Edit message text with automatic custom emoji fallback."""
    try:
        return await message.edit_text(text, reply_markup=reply_markup, **kwargs)
    except TelegramBadRequest as exc:
        if not is_custom_emoji_error(exc):
            raise
        logger.warning(f"[ui_icons] Custom emoji rejected on edit_text ({exc}); retrying with fallback.")
        return await message.edit_text(
            strip_custom_emoji_html(text),
            reply_markup=strip_custom_emoji_markup(reply_markup),
            **kwargs,
        )


async def safe_edit_reply_markup(
    message: Message,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    **kwargs: Any,
) -> Any:
    """Edit message reply_markup with automatic custom emoji fallback."""
    try:
        return await message.edit_reply_markup(reply_markup=reply_markup, **kwargs)
    except TelegramBadRequest as exc:
        if not is_custom_emoji_error(exc):
            raise
        logger.warning(f"[ui_icons] Custom emoji rejected on edit_reply_markup ({exc}); retrying with fallback.")
        return await message.edit_reply_markup(
            reply_markup=strip_custom_emoji_markup(reply_markup),
            **kwargs,
        )
