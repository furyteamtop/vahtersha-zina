"""Дополнительные проверки новичков: ссылки, общая база спамеров CAS, профиль.

Капчу «с кнопками» умный бот может пройти, поэтому Зина смотрит ещё и на то,
кто пришёл (CAS, био, личный канал) и что он присылает первые сутки (ссылки).
"""

from __future__ import annotations

import asyncio
import re
from typing import Iterable

import aiohttp
from aiogram import Bot
from aiogram.enums import MessageEntityType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, User

from . import spam

CAS_URL = "https://api.cas.chat/check"
CAS_TIMEOUT = 3  # сек: CAS не ответил — пропускаем к капче, а не держим человека

_LINK_ENTITIES = {MessageEntityType.URL, MessageEntityType.TEXT_LINK, MessageEntityType.MENTION}
# на случай, если Telegram не распознал ссылку: «t.me/xxx» жирными буквами, «t . me / xxx»
_LINK_TEXT = re.compile(r"t\.me/|telegram\.(me|dog)/|https?://|www\.")


def has_link(message: Message) -> bool:
    """Ссылка, @упоминание, пересылка, кнопки или контакт — всё, через что спамер уводит к себе."""
    if message.forward_origin or message.contact or message.reply_markup or message.via_bot or message.story:
        return True
    for entity in (message.entities or []) + (message.caption_entities or []):
        if entity.type in _LINK_ENTITIES:
            return True
    text = "\n".join(p for p in (message.text, message.caption) if p)
    return bool(text) and any(_LINK_TEXT.search(v.replace(" ", "")) for v in spam.variants(text))


async def cas_banned(user_id: int) -> bool:
    """Есть ли человек в базе CAS (cas.chat). Уходит только id. Ошибка сети — считаем, что нет."""
    try:
        timeout = aiohttp.ClientTimeout(total=CAS_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(CAS_URL, params={"user_id": str(user_id)}) as resp:
                data = await resp.json(content_type=None)
        return bool(data.get("ok"))
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError):
        return False


async def profile_is_spam(bot: Bot, user: User, words: Iterable[str]) -> bool:
    """Спам в юзернейме, био или названии личного канала («смотри в профиле»)."""
    if user.username and spam.is_spam(user.username, words):
        return True
    try:
        info = await bot.get_chat(user.id)
    except TelegramAPIError:
        return False
    parts = [info.bio or ""]
    if info.personal_chat:
        parts += [info.personal_chat.title or "", info.personal_chat.username or ""]
    return spam.is_spam("\n".join(p for p in parts if p), words)
