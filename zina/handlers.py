from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Optional, Set, Tuple

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, Filter
from aiogram.fsm.context import FSMContext
from aiogram.methods import SendMessage
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
    User,
)

from . import captcha, poster, protect, spam, texts
from .config import Config
from .storage import ChatSettings, Key, Memory, Pending, Review, Storage

log = logging.getLogger("zina")
router = Router()

GROUPS = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})
TELEGRAM_SERVICE_ID = 777000  # «Telegram»: автопересылка постов канала в обсуждение
MAX_HELD_MESSAGES = 10  # сколько комментариев новичка держим до проверки (альбом — до 10 штук)
TEXT_LIMIT, CAPTION_LIMIT = 4096, 1024
PROBATION_SECONDS = 24 * 3600  # испытательный срок после капчи: без ссылок, @упоминаний и пересылок
MIN_ANSWER_SECONDS = 2.0  # быстрее человек не успеет прочитать вопрос — отвечает бот


# ---------- вспомогательное ----------

async def safe_delete(bot: Bot, chat_id: int, message_id: Optional[int]) -> bool:
    if message_id is None:
        return False
    try:
        return await bot.delete_message(chat_id, message_id)
    except TelegramAPIError:
        return False


async def get_admins(bot: Bot, mem: Memory, chat_id: int, *, fresh: bool = False) -> Set[int]:
    admins = None if fresh else mem.cached_admins(chat_id)
    if admins is None:
        try:
            members = await bot.get_chat_administrators(chat_id)
            admins = {m.user.id for m in members}
        except TelegramAPIError:
            return set()
        mem.set_admins(chat_id, admins)
    return admins


async def get_linked_channel(bot: Bot, mem: Memory, chat_id: int) -> Optional[int]:
    known, linked = mem.cached_linked(chat_id)
    if not known:
        try:
            linked = (await bot.get_chat(chat_id)).linked_chat_id
        except TelegramAPIError:
            linked = None
        mem.set_linked(chat_id, linked)
    return linked


async def is_admin_message(message: Message, bot: Bot, mem: Memory) -> bool:
    if message.sender_chat:
        # анонимный администратор или владелец канала, пишущий от имени своего канала
        return message.sender_chat.id in (
            message.chat.id,
            await get_linked_channel(bot, mem, message.chat.id),
        )
    if message.from_user is None:
        return False
    return message.from_user.id in await get_admins(bot, mem, message.chat.id, fresh=True)


class IsAdmin(Filter):
    async def __call__(self, message: Message, bot: Bot, mem: Memory) -> bool:
        return await is_admin_message(message, bot, mem)


async def punish(bot: Bot, cfg: Config, mem: Memory, chat_id: int, user_id: int, name: str) -> None:
    if cfg.fail_ban_minutes <= 0:
        return
    until = int(time.time()) + cfg.fail_ban_minutes * 60
    try:
        await bot.ban_chat_member(chat_id, user_id, until_date=until, revoke_messages=True)
        mem.record_ban(chat_id, user_id, name, until)
    except TelegramAPIError:
        pass


async def ban_forever(bot: Bot, mem: Memory, chat_id: int, user_id: int, name: str) -> None:
    mem.unverify((chat_id, user_id))
    try:
        await bot.ban_chat_member(chat_id, user_id, revoke_messages=True)
        mem.record_ban(chat_id, user_id, name, None)
    except TelegramAPIError:
        pass


def text_of(message: Message) -> str:
    parts = [message.text or "", message.caption or ""]
    if message.poll:
        parts.append(message.poll.question)
        parts.extend(o.text for o in message.poll.options)
    return "\n".join(p for p in parts if p)


def user_name_is_spam(user: User, words) -> bool:
    return spam.is_spam(user.full_name, words)


# ---------- публикация комментария после проверки ----------

def reply_target(message: Message) -> dict:
    """Куда отвечать, чтобы сообщение попало в ту же ветку комментариев."""
    if message.chat.is_forum and message.message_thread_id:
        return {"message_thread_id": message.message_thread_id}
    target = (
        message.reply_to_message.message_id if message.reply_to_message else message.message_thread_id
    )
    if not target:
        return {}
    return {"reply_parameters": ReplyParameters(message_id=target, allow_sending_without_reply=True)}


def build_copies(message: Message, chat_id: int, header: str, where: Optional[dict] = None) -> list:
    """Копия комментария от имени бота с подписью автора сверху. where — куда отвечать (по умолчанию в ту же ветку)."""
    where = reply_target(message) if where is None else where
    copy = message.send_copy(chat_id, parse_mode=ParseMode.HTML, **where)
    body_len = len(message.text or message.caption or "")
    if isinstance(copy, SendMessage) and body_len + len(header) < TEXT_LIMIT:
        return [copy.model_copy(update={"text": f"{header}\n{message.html_text}", "entities": None})]
    if "caption" in type(copy).model_fields and body_len + len(header) < CAPTION_LIMIT:
        caption = f"{header}\n{message.html_text}" if message.caption else header
        return [copy.model_copy(update={"caption": caption, "caption_entities": None})]
    # стикер, кружок и т.п. без подписи — сначала имя автора, потом само сообщение
    return [SendMessage(chat_id=chat_id, text=header, parse_mode=ParseMode.HTML, **where), copy]


async def republish(bot: Bot, chat_id: int, user: User, messages: list) -> bool:
    header = texts.REPOST_HEADER.format(mention=user.mention_html())
    ok = True
    for message in messages:
        try:
            for method in build_copies(message, chat_id, header):
                await bot(method)
        except (TelegramAPIError, TypeError) as e:  # TypeError — тип сообщения нельзя скопировать
            log.warning("Не удалось опубликовать комментарий: %s", type(e).__name__)
            ok = False
    return ok


# ---------- капча ----------

async def expire_captcha(bot: Bot, cfg: Config, mem: Memory, key: Key) -> None:
    await asyncio.sleep(cfg.captcha_timeout)
    pending = mem.pending.pop(key, None)
    if pending is None:
        return
    chat_id, user_id = key
    mem.stat(chat_id).failed += 1
    await safe_delete(bot, chat_id, pending.message_id)
    name = pending.messages[0].from_user.first_name if pending.messages else "Без имени"
    await punish(bot, cfg, mem, chat_id, user_id, name)


async def send_captcha(message: Message, bot: Bot, cfg: Config, mem: Memory, key: Key, pending: Pending) -> None:
    user = message.from_user
    challenge = captcha.generate()
    pending.correct = challenge.correct

    buttons = [
        InlineKeyboardButton(text=option, callback_data=f"z:{user.id}:{i}")
        for i, option in enumerate(challenge.options)
    ]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 3] for i in range(0, len(buttons), 3)])
    text = texts.CAPTCHA.format(
        greeting=captcha.greeting(),
        mention=user.mention_html(user.first_name),
        task=challenge.task,
        timeout=cfg.captcha_timeout,
    )

    # Комментарии к посту — это ветка, растущая из пересланного поста.
    # Отвечаем в ту же ветку, чтобы человек увидел вопрос под постом.
    kwargs = {}
    if message.chat.is_forum and message.message_thread_id:
        kwargs["message_thread_id"] = message.message_thread_id
    else:
        root = message.message_thread_id or (
            message.reply_to_message.message_id if message.reply_to_message else None
        )
        if root:
            kwargs["reply_parameters"] = ReplyParameters(message_id=root, allow_sending_without_reply=True)

    try:
        sent = await bot.send_message(message.chat.id, text, reply_markup=keyboard, **kwargs)
    except TelegramAPIError as e:
        log.warning("Не удалось отправить капчу: %s", e.message)
        mem.pending.pop(key, None)
        return
    if mem.pending.get(key) is not pending:
        await safe_delete(bot, message.chat.id, sent.message_id)
        return
    pending.message_id = sent.message_id
    pending.sent_at = time.monotonic()
    pending.task = asyncio.create_task(expire_captcha(bot, cfg, mem, key))


@router.callback_query(F.data.startswith("z:"))
async def on_captcha_answer(cb: CallbackQuery, bot: Bot, cfg: Config, mem: Memory, store: Storage) -> None:
    try:
        _, uid, idx = cb.data.split(":")
        user_id, answer = int(uid), int(idx)
    except ValueError:
        await cb.answer()
        return
    if cb.from_user.id != user_id:
        await cb.answer(texts.NOT_YOURS, show_alert=True)
        return
    if cb.message is None:
        await cb.answer()
        return

    chat_id = cb.message.chat.id
    key = (chat_id, user_id)
    pending = mem.pending.get(key)
    if pending is None or pending.message_id != cb.message.message_id:
        await cb.answer(texts.EXPIRED, show_alert=True)
        await safe_delete(bot, chat_id, cb.message.message_id)
        return
    del mem.pending[key]
    if pending.task:
        pending.task.cancel()

    settings = store.get(chat_id)
    too_fast = settings.speed and time.monotonic() - pending.sent_at < MIN_ANSWER_SECONDS
    if answer == pending.correct and not too_fast:
        mem.verify(key, PROBATION_SECONDS if settings.probation else 0)
        mem.stat(chat_id).passed += 1
        held, links = pending.messages, []
        if settings.probation:
            held = [m for m in pending.messages if not protect.has_link(m)]
            links = [m for m in pending.messages if protect.has_link(m)]
        await safe_delete(bot, chat_id, cb.message.message_id)
        published = await republish(bot, chat_id, cb.from_user, held)
        if links:
            reply = texts.PASSED_REVIEW
        else:
            reply = texts.PASSED if published else texts.PASSED_RESEND
        await cb.answer(reply, show_alert=True)
        if links:
            await hold_for_review(bot, mem, chat_id, cb.message.chat.title, cb.from_user, links)
    else:
        mem.stat(chat_id).failed += 1
        await cb.answer(texts.failed(cfg.fail_ban_minutes), show_alert=True)
        await safe_delete(bot, chat_id, cb.message.message_id)
        await punish(bot, cfg, mem, chat_id, user_id, cb.from_user.first_name)


# ---------- модерация: ссылки новичков ----------

def review_markup(review_id: str, in_chat: bool) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(text="✅ Пустить", callback_data=f"m:ok:{review_id}"),
        InlineKeyboardButton(text="🚫 В бан", callback_data=f"m:ban:{review_id}"),
    ]
    if in_chat:  # в чате текст не показываем всем — только админу во всплывающем окне
        row.insert(0, InlineKeyboardButton(text="👁 Показать", callback_data=f"m:show:{review_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


async def hold_for_review(
    bot: Bot, mem: Memory, chat_id: int, chat_title: Optional[str], user: User, messages: list
) -> None:
    """Сообщения уже удалены из чата. Показываем их админам в личке: пустить или в бан."""
    if mem.review_for((chat_id, user.id)):
        return  # уже ждёт решения — новые ссылки просто убираем, админов не заваливаем
    review = Review(chat_id, user, messages)
    review_id = mem.add_review(review)
    review.text = texts.REVIEW.format(mention=user.mention_html(), chat=html.escape(chat_title or "чат"))
    header = texts.REPOST_HEADER.format(mention=user.mention_html())

    for admin_id in await get_admins(bot, mem, chat_id):
        try:
            for message in messages:
                for method in build_copies(message, admin_id, header, where={}):
                    await bot(method)
            card = await bot.send_message(admin_id, review.text, reply_markup=review_markup(review_id, False))
        except (TelegramAPIError, TypeError):
            continue  # админ не нажимал «Старт» у Зины (или это бот) — написать ему нельзя
        review.cards.append((admin_id, card.message_id))

    if not review.cards:  # ни одному админу не написать — карточка в чат, под тот же пост
        review.text = texts.REVIEW_IN_CHAT.format(mention=user.mention_html())
        try:
            card = await bot.send_message(
                chat_id, review.text, reply_markup=review_markup(review_id, True), **reply_target(messages[0])
            )
            review.cards.append((chat_id, card.message_id))
        except TelegramAPIError as e:
            log.warning("Не удалось отправить карточку модерации: %s", e.message)


@router.callback_query(F.data.startswith("m:"))
async def on_review(cb: CallbackQuery, bot: Bot, mem: Memory) -> None:
    try:
        _, action, review_id = cb.data.split(":")
    except ValueError:
        await cb.answer()
        return
    review = mem.reviews.get(review_id)
    if review is None:
        await cb.answer(texts.REVIEW_GONE, show_alert=True)
        return
    if cb.from_user.id not in await get_admins(bot, mem, review.chat_id, fresh=True):
        await cb.answer(texts.REVIEW_ADMINS_ONLY, show_alert=True)
        return
    if action == "show":
        shown = "\n\n".join(text_of(m) or "[без текста]" for m in review.messages)
        await cb.answer(shown[:200], show_alert=True)
        return
    if action not in ("ok", "ban"):
        await cb.answer()
        return

    del mem.reviews[review_id]
    key = (review.chat_id, review.user.id)
    admin = html.escape(cb.from_user.first_name)
    if action == "ok":
        mem.verify(key)  # без испытательного срока: админ поручился — дальше ссылки можно
        published = await republish(bot, review.chat_id, review.user, review.messages)
        verdict = texts.REVIEW_APPROVED if published else texts.REVIEW_APPROVED_RESEND
        await cb.answer("Пустила 🙂" if published else "Пустила, но опубликовать не вышло.")
    else:
        mem.stat(review.chat_id).failed += 1
        await ban_forever(bot, mem, review.chat_id, review.user.id, review.user.first_name)
        verdict = texts.REVIEW_BANNED
        await cb.answer("Выгнала 🧹")
    for chat_id, message_id in review.cards:
        try:
            await bot.edit_message_text(
                f"{review.text}\n\n{verdict.format(admin=admin)}", chat_id=chat_id, message_id=message_id
            )
        except TelegramAPIError:
            pass


# ---------- команды админов в группе ----------
# Отвечаем админу в личку, чтобы участники не видели статистику, стоп-слова и список банов.
# Кнопки несут id группы («g:-100…:menu», «u:-100…:20») и поэтому работают и из лички.

def for_chat(title: Optional[str], text: str) -> str:
    return texts.FOR_CHAT.format(chat=html.escape(title or "группа")) + text


async def chat_title(bot: Bot, chat_id: int) -> Optional[str]:
    try:
        return getattr(await bot.get_chat(chat_id), "title", None)
    except TelegramAPIError:
        return None


async def answer_admin(message: Message, bot: Bot, text: str, reply_markup=None) -> None:
    """Ответ — в личку, команду из чата убираем. Не вышло (анонимный админ, не нажимал «Старт») — в чат."""
    can_dm = message.sender_chat is None and message.from_user is not None
    if can_dm:
        try:
            await bot.send_message(message.from_user.id, for_chat(message.chat.title, text), reply_markup=reply_markup)
        except TelegramAPIError:
            pass
        else:
            await safe_delete(bot, message.chat.id, message.message_id)
            return
    await message.reply(text + texts.ADMIN_DM_HINT if can_dm else text, reply_markup=reply_markup)


async def edit_admin_view(cb: CallbackQuery, bot: Bot, chat_id: int, text: str, reply_markup) -> None:
    if cb.message.chat.id != chat_id:  # в личке — напоминаем, о какой группе речь
        text = for_chat(await chat_title(bot, chat_id), text)
    try:
        await cb.message.edit_text(text, reply_markup=reply_markup)
    except TelegramAPIError:
        pass


def button_chat(cb: CallbackQuery, rest: str) -> Tuple[int, str]:
    """(группа, остаток данных кнопки). У старых кнопок id группы нет — тогда это чат с кнопкой."""
    head, _, tail = rest.partition(":")
    if head.lstrip("-").isdigit():
        return int(head), tail
    return cb.message.chat.id, rest


async def status_view(bot: Bot, mem: Memory, store: Storage, chat_id: int):
    s = store.get(chat_id)
    st = mem.stat(chat_id)
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
        rights_ok = me.status == ChatMemberStatus.CREATOR or (
            me.status == ChatMemberStatus.ADMINISTRATOR
            and me.can_delete_messages
            and me.can_restrict_members
        )
    except TelegramAPIError:
        rights_ok = False
    text = texts.STATUS.format(
        rights="✅ всё в порядке" if rights_ok else "❌ " + texts.NEED_RIGHTS,
        guard=", ".join(label for name, label, _ in GUARD_OPTIONS if getattr(s, name)) or "только капча",
        words=len(s.words),
        deleted=st.deleted,
        passed=st.passed,
        failed=st.failed,
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🛡 Защита", callback_data=f"g:{chat_id}:menu")]]
    )
    return text, markup


@router.message(GROUPS, Command("zina", "start", "help"), IsAdmin())
async def cmd_status(message: Message, bot: Bot, mem: Memory, store: Storage) -> None:
    text, markup = await status_view(bot, mem, store, message.chat.id)
    await answer_admin(message, bot, text, markup)


# поле ChatSettings, короткое название, кнопка
GUARD_OPTIONS = [
    ("probation", "испытательный срок", "Сутки без ссылок"),
    ("speed", "быстрый ответ", "Быстрый ответ = бот"),
    ("cas", "база CAS", "База спамеров CAS"),
    ("profile", "профиль", "Проверка профиля"),
    ("block_channels", "чужие каналы", "Не пускать чужие каналы"),
]


def guard_view(s: ChatSettings, chat_id: int):
    rows = [
        [InlineKeyboardButton(text=f"{'✅' if getattr(s, name) else '⬜️'} {button}",
                              callback_data=f"g:{chat_id}:t:{name}")]
        for name, _, button in GUARD_OPTIONS
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"g:{chat_id}:back")])
    return texts.GUARD_MENU.format(seconds=round(MIN_ANSWER_SECONDS)), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("g:"))
async def on_guard_menu(cb: CallbackQuery, bot: Bot, mem: Memory, store: Storage) -> None:
    if cb.message is None:
        await cb.answer()
        return
    chat_id, action = button_chat(cb, cb.data[2:])
    if cb.from_user.id not in await get_admins(bot, mem, chat_id, fresh=True):
        await cb.answer(texts.GUARD_ADMINS_ONLY, show_alert=True)
        return
    s = store.get(chat_id)
    if action == "back":
        text, markup = await status_view(bot, mem, store, chat_id)
    else:
        if action.startswith("t:"):
            name = action[2:]
            if name not in {n for n, _, _ in GUARD_OPTIONS}:
                await cb.answer()
                return
            setattr(s, name, not getattr(s, name))
            store.save(chat_id, s)
        text, markup = guard_view(s, chat_id)
    await cb.answer()
    await edit_admin_view(cb, bot, chat_id, text, markup)


def unban_view(mem: Memory, chat_id: int):
    bans = mem.active_bans(chat_id)
    if not bans:
        return texts.UNBAN_EMPTY, None
    rows = []
    for user_id, (name, until) in reversed(list(bans.items())):
        when = "навсегда" if until is None else "до " + time.strftime("%H:%M", time.localtime(until))
        rows.append([InlineKeyboardButton(text=f"🔓 {name[:30]} ({when})", callback_data=f"u:{chat_id}:{user_id}")])
    return texts.UNBAN_LIST, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(GROUPS, Command("unban"), IsAdmin())
async def cmd_unban(message: Message, bot: Bot, mem: Memory) -> None:
    text, markup = unban_view(mem, message.chat.id)
    await answer_admin(message, bot, text, markup)


@router.callback_query(F.data.startswith("u:"))
async def on_unban(cb: CallbackQuery, bot: Bot, mem: Memory) -> None:
    if cb.message is None:
        await cb.answer()
        return
    chat_id, rest = button_chat(cb, cb.data[2:])
    if not rest:  # старая кнопка «u:<пользователь>» — без id группы
        chat_id, rest = cb.message.chat.id, cb.data[2:]
    if cb.from_user.id not in await get_admins(bot, mem, chat_id, fresh=True):
        await cb.answer(texts.UNBAN_ADMINS_ONLY, show_alert=True)
        return
    try:
        user_id = int(rest)
        await bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
    except (ValueError, TelegramAPIError):
        await cb.answer(texts.UNBAN_FAILED, show_alert=True)
        return
    name = mem.forget_ban(chat_id, user_id)
    await cb.answer(f"{name or 'Человек'} снова может писать 🙂")
    text, markup = unban_view(mem, chat_id)
    await edit_admin_view(cb, bot, chat_id, text, markup)


@router.message(GROUPS, Command("addword"), IsAdmin())
async def cmd_addword(message: Message, bot: Bot, command: CommandObject, store: Storage) -> None:
    new = [w.strip().lower() for w in (command.args or "").split(",") if w.strip()]
    if not new:
        await answer_admin(message, bot, "Напишите так: <code>/addword казино, ставки</code>")
        return
    s = store.get(message.chat.id)
    s.words = sorted(set(s.words) | set(new))
    store.save(message.chat.id, s)
    await answer_admin(message, bot, f"Записала. Стоп-слов теперь: {len(s.words)}.")


@router.message(GROUPS, Command("delword"), IsAdmin())
async def cmd_delword(message: Message, bot: Bot, command: CommandObject, store: Storage) -> None:
    gone = {w.strip().lower() for w in (command.args or "").split(",") if w.strip()}
    s = store.get(message.chat.id)
    s.words = [w for w in s.words if w not in gone]
    store.save(message.chat.id, s)
    await answer_admin(message, bot, f"Вычеркнула. Стоп-слов осталось: {len(s.words)}.")


@router.message(GROUPS, Command("words"), IsAdmin())
async def cmd_words(message: Message, bot: Bot, store: Storage) -> None:
    words = store.get(message.chat.id).words
    if not words:
        await answer_admin(message, bot, "Своих стоп-слов нет — работаю по встроенному списку.")
        return
    listing = ", ".join(f"<code>{w}</code>" for w in words)
    await answer_admin(message, bot, f"Стоп-слова: {listing}")


@router.message(GROUPS, Command("channels"), IsAdmin())
async def cmd_channels(message: Message, bot: Bot, command: CommandObject, store: Storage) -> None:
    arg = (command.args or "").strip().lower()
    if arg not in ("on", "off"):
        await answer_admin(
            message,
            bot,
            "<code>/channels on</code> — удалять комментарии от имени чужих каналов\n"
            "<code>/channels off</code> — пропускать их (спам-фильтр всё равно работает)"
        )
        return
    s = store.get(message.chat.id)
    s.block_channels = arg == "on"
    store.save(message.chat.id, s)
    await answer_admin(message, bot, "Каналы теперь не пускаю." if s.block_channels else "Каналы пускаю.")


# ---------- охрана ----------

@router.message(GROUPS, F.new_chat_members | F.left_chat_member)
async def drop_service_message(message: Message, bot: Bot) -> None:
    await safe_delete(bot, message.chat.id, message.message_id)


@router.message(GROUPS)
async def guard(message: Message, bot: Bot, cfg: Config, mem: Memory, store: Storage) -> None:
    await check_message(message, bot, cfg, mem, store, edited=False)


@router.edited_message(GROUPS)
async def guard_edited(message: Message, bot: Bot, cfg: Config, mem: Memory, store: Storage) -> None:
    await check_message(message, bot, cfg, mem, store, edited=True)


async def check_message(
    message: Message, bot: Bot, cfg: Config, mem: Memory, store: Storage, edited: bool
) -> None:
    chat_id = message.chat.id
    if message.is_automatic_forward:
        # пост канала, пересланный в обсуждение: запоминаем, где ветка его комментариев
        await poster.learn_thread_root(bot, mem, store, message)
        return
    if message.reply_to_message and message.reply_to_message.is_automatic_forward:
        await poster.learn_thread_root(bot, mem, store, message.reply_to_message)
    settings = store.get(chat_id)
    stats = mem.stat(chat_id)
    text = text_of(message)

    # Комментарий от имени канала (или анонимного админа)
    if message.sender_chat:
        sender_id = message.sender_chat.id
        if sender_id == chat_id or sender_id == await get_linked_channel(bot, mem, chat_id):
            return
        if settings.block_channels or spam.is_spam(text, settings.words):
            if await safe_delete(bot, chat_id, message.message_id):
                stats.deleted += 1
        return

    user = message.from_user
    if user is None or user.is_bot or user.id == TELEGRAM_SERVICE_ID:
        return
    if user.id in await get_admins(bot, mem, chat_id):
        return

    key = (chat_id, user.id)
    is_spam = spam.is_spam(text, settings.words)

    was_verified = mem.is_verified(key)
    deleted = False
    if not was_verified:
        deleted = await safe_delete(bot, chat_id, message.message_id)
        if deleted:
            stats.deleted += 1
        if edited:
            return

    # Пока Telegram удалял комментарий, пользователь мог пройти капчу.
    # Проверяем заново до создания Pending и учитываем испытательный срок.
    if was_verified or mem.is_verified(key):
        on_probation = settings.probation and mem.on_probation(key)
        link = on_probation and protect.has_link(message)
        if not (is_spam or link):
            if deleted:
                await republish(bot, chat_id, user, [message])
            return
        if was_verified and await safe_delete(bot, chat_id, message.message_id):
            stats.deleted += 1
        if is_spam and on_probation:  # только что прошёл капчу и сразу шлёт спам — бот
            stats.failed += 1
            await ban_forever(bot, mem, chat_id, user.id, user.first_name)
        elif link:  # ссылка от новичка: решают админы
            await hold_for_review(bot, mem, chat_id, message.chat.title, user, [message])
        return

    pending = mem.pending.get(key)
    if pending is not None:
        if is_spam:
            mem.pending.pop(key, None)
            if pending.task:
                pending.task.cancel()
            await safe_delete(bot, chat_id, pending.message_id)
            stats.failed += 1
            await ban_forever(bot, mem, chat_id, user.id, user.first_name)
        elif len(pending.messages) < MAX_HELD_MESSAGES:
            pending.messages.append(message)
        return
    if is_spam or user_name_is_spam(user, settings.words):
        stats.failed += 1
        await ban_forever(bot, mem, chat_id, user.id, user.first_name)
        return

    # Вопрос задаём после проверок CAS и профиля. Pending создаём сразу, чтобы следующие
    # сообщения (альбом, «ау?») встали в очередь, а не запустили вторую капчу.
    pending = Pending(messages=[message])
    mem.pending[key] = pending
    if await is_known_spammer(bot, user, settings):
        if mem.pending.get(key) is pending:
            mem.pending.pop(key)
            stats.failed += 1
            await ban_forever(bot, mem, chat_id, user.id, user.first_name)
        return
    if mem.pending.get(key) is pending:  # пока проверяли, могли забанить за спам
        await send_captcha(message, bot, cfg, mem, key, pending)


async def is_known_spammer(bot: Bot, user: User, settings: ChatSettings) -> bool:
    checks = []
    if settings.cas:
        checks.append(protect.cas_banned(user.id))
    if settings.profile:
        checks.append(protect.profile_is_spam(bot, user, settings.words))
    return any(await asyncio.gather(*checks)) if checks else False


# ---------- бота добавили / удалили / поменяли права ----------

@router.my_chat_member(GROUPS)
async def on_my_status(event: ChatMemberUpdated, bot: Bot, mem: Memory, store: Storage) -> None:
    chat_id = event.chat.id
    new = event.new_chat_member
    if new.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
        store.delete(chat_id)  # убрали из чата — стираем и настройки
        mem.forget_chat(chat_id)
        return

    if new.status == ChatMemberStatus.ADMINISTRATOR:
        if new.can_delete_messages and new.can_restrict_members:
            text = texts.ON_DUTY
        else:
            text = texts.NEED_RIGHTS
    elif new.status == ChatMemberStatus.MEMBER:
        text = texts.NEED_RIGHTS
    else:
        return
    try:
        await bot.send_message(chat_id, text)
    except TelegramAPIError:
        pass


# ---------- личка ----------

@router.message(F.chat.type == ChatType.PRIVATE, CommandStart())
@router.message(F.chat.type == ChatType.PRIVATE, Command("help"))
async def cmd_start(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    me = await bot.me()
    await message.answer(texts.HELP.format(username=me.username))


@router.message(F.chat.type == ChatType.PRIVATE, Command("privacy"))
async def cmd_privacy(message: Message) -> None:
    await message.answer(texts.PRIVACY)


@router.message(F.chat.type == ChatType.PRIVATE)
async def private_other(message: Message, bot: Bot) -> None:
    me = await bot.me()
    await message.answer(texts.HELP.format(username=me.username))
