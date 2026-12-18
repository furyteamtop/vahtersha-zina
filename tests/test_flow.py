"""Сценарии целиком: апдейты Telegram идут через диспетчер, ответы API подменены."""

import asyncio
import itertools
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import (
    AnswerCallbackQuery,
    BanChatMember,
    DeleteMessage,
    EditMessageText,
    GetChat,
    GetChatAdministrators,
    GetChatMember,
    SendMessage,
    SendPhoto,
    SendSticker,
    UnbanChatMember,
)
from aiogram.types import Message, Update

from zina import protect
from zina.config import Config
from zina.handlers import router
from zina.storage import Memory, Storage

GROUP = -1001
CHANNEL = -1002
ALIEN_CHANNEL = -1003
ADMIN = 10
USER = 20
THREAD_ROOT = 500


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self._ids = itertools.count(1000)
        self.bios = {}  # user_id -> био в профиле
        self.blocked = set()  # кому бот не может написать (не нажимал «Старт»)

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetChatAdministrators):
            return [SimpleNamespace(user=SimpleNamespace(id=ADMIN))]
        if isinstance(method, GetChat):
            if method.chat_id > 0:  # профиль пользователя
                return SimpleNamespace(bio=self.bios.get(method.chat_id), personal_chat=None)
            return SimpleNamespace(linked_chat_id=CHANNEL)
        if isinstance(method, GetChatMember):
            return SimpleNamespace(status="administrator", can_delete_messages=True, can_restrict_members=True)
        if isinstance(method, SendMessage):
            if method.chat_id in self.blocked:
                raise TelegramForbiddenError(method=method, message="Forbidden: bot can't initiate conversation")
            return Message.model_validate(
                {"message_id": next(self._ids), "date": int(time.time()),
                 "chat": {"id": method.chat_id, "type": "supergroup"}, "text": method.text}
            )
        return True

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    def of(self, kind):
        return [c for c in self.calls if isinstance(c, kind)]


_update_ids = itertools.count(1)
_message_ids = itertools.count(1)


def comment(text, user_id=USER, sender_chat=None, name="Вася", **extra):
    """Комментарий в ветке поста. text=None — сообщение без текста (передайте фото/стикер в extra)."""
    msg = {
        "message_id": next(_message_ids),
        "date": int(time.time()),
        "chat": {"id": GROUP, "type": "supergroup", "title": "Обсуждение"},
        "from": {"id": user_id, "is_bot": False, "first_name": name},
        "message_thread_id": THREAD_ROOT,
        "reply_to_message": {
            "message_id": THREAD_ROOT, "date": int(time.time()),
            "chat": {"id": GROUP, "type": "supergroup"}, "text": "пост",
        },
    }
    if sender_chat:
        msg["from"] = {"id": 136817688, "is_bot": True, "first_name": "Channel_Bot"}
        msg["sender_chat"] = {"id": sender_chat, "type": "channel", "title": "Канал"}
    if text is not None:
        msg["text"] = text
    msg.update(extra)
    return Update.model_validate({"update_id": next(_update_ids), "message": msg})


def press(user_id, data, message_id, chat_id=GROUP):
    """Нажатие кнопки. chat_id > 0 — кнопка в личке у пользователя."""
    return Update.model_validate({
        "update_id": next(_update_ids),
        "callback_query": {
            "id": str(next(_update_ids)), "chat_instance": "x", "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "Кто-то"},
            "message": {"message_id": message_id, "date": int(time.time()),
                        "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"},
                        "text": "капча"},
        },
    })


class FlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session = FakeSession()
        self.bot = Bot("42:TEST", session=self.session)
        self.store = Storage(f"{self.tmp.name}/z.db")
        self.mem = Memory(self.store)
        self.cfg = Config(token="x", captcha_timeout=60, fail_ban_minutes=15, db_path="")
        self.dp = Dispatcher(cfg=self.cfg, mem=self.mem, store=self.store)
        self.dp.include_router(router)
        self.cas = mock.patch.object(protect, "cas_banned", mock.AsyncMock(return_value=False))
        self.cas_banned = self.cas.start()

    async def asyncTearDown(self):
        self.cas.stop()
        for p in self.mem.pending.values():
            if p.task:
                p.task.cancel()
        router._parent_router = None  # чтобы следующий тест мог подключить router заново
        self.tmp.cleanup()

    async def feed(self, update):
        await self.dp.feed_update(self.bot, update)

    def captcha(self):
        p = self.mem.pending[(GROUP, USER)]
        p.sent_at -= 10  # будто человек читал вопрос 10 секунд
        return p

    async def pass_captcha(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.mem.is_verified((GROUP, USER)))

    async def test_newcomer_gets_captcha_and_passes(self):
        await self.feed(comment("Привет всем"))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)
        sent = self.session.of(SendMessage)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].reply_parameters.message_id, THREAD_ROOT)
        self.assertIn("пропуск", sent[0].text)

        # пока висит капча — новые сообщения удаляются, новой капчи нет
        await self.feed(comment("ау?"))
        self.assertEqual(len(self.session.of(DeleteMessage)), 2)
        self.assertEqual(len(self.session.of(SendMessage)), 1)

        p = self.captcha()
        # чужой человек жмёт кнопку — не засчитывается
        await self.feed(press(999, f"z:{USER}:{p.correct}", p.message_id))
        self.assertIn((GROUP, USER), self.mem.pending)

        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.mem.is_verified((GROUP, USER)))
        self.assertEqual(self.session.of(BanChatMember), [])

        deleted_before = len(self.session.of(DeleteMessage))
        await self.feed(comment("Нормальный комментарий"))
        self.assertEqual(len(self.session.of(DeleteMessage)), deleted_before)
        await self.feed(comment("Горячие фото в моём профиле"))
        self.assertEqual(len(self.session.of(DeleteMessage)), deleted_before + 1)

    async def pass_during_delete(self, text, deleted=True):
        await self.feed(comment("Первый"))
        p = self.captcha()
        second = comment(text)

        async def delete(bot, chat_id, message_id):
            # Ответ на первую капчу приходит, пока Telegram удаляет второй комментарий.
            if message_id == second.message.message_id:
                await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
                return deleted
            return True

        with mock.patch("zina.handlers.safe_delete", delete):
            await self.feed(second)
        self.assertNotIn((GROUP, USER), self.mem.pending)
        self.assertEqual(self.mem.stat(GROUP).passed, 1)

    async def test_pass_during_delete_republishes_without_second_captcha(self):
        await self.pass_during_delete("Второй")
        self.assertEqual(len(self.reposts()), 2)
        self.assertIn("Второй", self.reposts()[1].text)

    async def test_pass_during_failed_delete_does_not_duplicate_comment(self):
        await self.pass_during_delete("Второй", deleted=False)
        self.assertEqual(len(self.reposts()), 1)

    async def test_pass_during_delete_keeps_link_on_review(self):
        await self.pass_during_delete("https://example.com")
        self.assertIsNotNone(self.mem.review_for((GROUP, USER)))
        self.assertEqual(len([m for m in self.reposts() if m.chat_id == GROUP]), 1)

    async def test_wrong_answer_bans_temporarily(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        wrong = (p.correct + 1) % 3
        await self.feed(press(USER, f"z:{USER}:{wrong}", p.message_id))
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertGreater(bans[0].until_date, time.time() + 14 * 60)
        self.assertFalse(self.mem.is_verified((GROUP, USER)))

    async def test_timeout_bans(self):
        self.dp["cfg"] = Config(token="x", captcha_timeout=0, fail_ban_minutes=15, db_path="")
        await self.feed(comment("Привет"))
        await asyncio.sleep(0.05)
        self.assertNotIn((GROUP, USER), self.mem.pending)
        self.assertEqual(len(self.session.of(BanChatMember)), 1)

    async def test_spam_from_newcomer_is_banned_without_captcha(self):
        await self.feed(comment("пoрнo бесплатно, пиши в лс"))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)
        self.assertEqual(self.session.of(SendMessage), [])
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertIsNone(bans[0].until_date)

    async def test_spammy_name_is_banned(self):
        await self.feed(comment("привет", name="Катя 🔞 порно"))
        self.assertEqual(len(self.session.of(BanChatMember)), 1)

    async def test_channel_posts_admins_and_channels(self):
        await self.feed(comment("пост канала", is_automatic_forward=True, user_id=777000))
        await self.feed(comment("ответ от имени своего канала", sender_chat=CHANNEL))
        await self.feed(comment("я админ", user_id=ADMIN))
        self.assertEqual(self.session.of(DeleteMessage), [])

        await self.feed(comment("заходите ко мне", sender_chat=ALIEN_CHANNEL))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)

    async def test_old_button_does_not_consume_current_captcha(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id - 1))
        self.assertIs(self.captcha(), p)
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.mem.is_verified((GROUP, USER)))

    async def test_admin_commands_refresh_permissions(self):
        self.mem.set_admins(GROUP, {USER})
        await self.feed(comment("/addword казино", user_id=USER))
        self.assertEqual(self.dp["store"].get(GROUP).words, [])

    async def test_unban_refreshes_permissions(self):
        self.mem.set_admins(GROUP, {USER})
        self.mem.record_ban(GROUP, 30, "Вася", None)
        await self.feed(press(USER, "u:30", 555))
        self.assertEqual(self.session.of(UnbanChatMember), [])
        self.assertIn(30, self.mem.active_bans(GROUP))

    async def test_guard_menu_refreshes_permissions(self):
        self.mem.set_admins(GROUP, {USER})
        await self.feed(press(USER, "g:t:cas", 555))
        self.assertTrue(self.dp["store"].get(GROUP).cas)

    async def test_review_refreshes_permissions(self):
        await self.pass_captcha()
        await self.feed(comment("смотри t.me/my_channel", entities=[{"type": "url", "offset": 7, "length": 15}]))
        ban = self.dm()[-1].reply_markup.inline_keyboard[0][1].callback_data
        self.mem.set_admins(GROUP, {USER})
        await self.feed(press(USER, ban, 555))
        self.assertEqual(self.session.of(BanChatMember), [])
        self.assertEqual(len(self.mem.reviews), 1)

    async def test_admin_command_answers_in_private(self):
        command = comment("/words", user_id=ADMIN)
        await self.feed(command)
        reply = self.session.of(SendMessage)[-1]
        self.assertEqual(reply.chat_id, ADMIN)
        self.assertIn("Обсуждение", reply.text)  # о какой группе речь
        deleted = self.session.of(DeleteMessage)
        self.assertEqual([(d.chat_id, d.message_id) for d in deleted], [(GROUP, command.message.message_id)])

    async def test_admin_command_in_chat_when_private_closed(self):
        self.session.blocked.add(ADMIN)
        await self.feed(comment("/words", user_id=ADMIN))
        reply = self.session.of(SendMessage)[-1]
        self.assertEqual(reply.chat_id, GROUP)
        self.assertIn("Старт", reply.text)  # подсказка, как получать ответы в личку
        self.assertEqual(self.session.of(DeleteMessage), [])

    async def test_anonymous_admin_answered_in_chat(self):
        await self.feed(comment("/words", sender_chat=CHANNEL))
        reply = self.session.of(SendMessage)[-1]
        self.assertEqual(reply.chat_id, GROUP)
        self.assertNotIn("Старт", reply.text)  # анонимному в личку не написать — не советуем

    async def test_admin_adds_custom_word(self):
        await self.feed(comment("/addword казино, ставки", user_id=ADMIN))
        self.assertEqual(self.dp["store"].get(GROUP).words, ["казино", "ставки"])
        # не-админ команду выполнить не может — это обычное сообщение новичка
        await self.feed(comment("/addword привет"))
        self.assertEqual(self.dp["store"].get(GROUP).words, ["казино", "ставки"])
        self.assertIn((GROUP, USER), self.mem.pending)

    async def test_channel_owner_can_use_commands(self):
        await self.feed(comment("/addword казино", sender_chat=CHANNEL))
        self.assertEqual(self.dp["store"].get(GROUP).words, ["казино"])
        await self.feed(comment("/addword чужое", sender_chat=ALIEN_CHANNEL))
        self.assertEqual(self.dp["store"].get(GROUP).words, ["казино"])

    def reposts(self):
        """Что Зина опубликовала, кроме самой капчи."""
        return [c for c in self.session.calls
                if isinstance(c, (SendMessage, SendPhoto, SendSticker)) and "пропуск" not in (getattr(c, "text", "") or "")]

    async def test_comment_is_published_after_passing(self):
        await self.feed(comment("Классный пост, <спасибо>!"))
        await self.feed(comment("И ещё вопрос"))  # второй, пока висит капча
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))

        posts = self.reposts()
        self.assertEqual(len(posts), 2)
        self.assertIn('href="tg://user?id=20"', posts[0].text)
        self.assertIn("Классный пост, &lt;спасибо&gt;!", posts[0].text)  # HTML экранирован
        self.assertIn("И ещё вопрос", posts[1].text)
        self.assertEqual(posts[0].reply_parameters.message_id, THREAD_ROOT)
        answer = self.session.of(AnswerCallbackQuery)[-1]
        self.assertIn("опубликовала", answer.text)

    async def test_photo_and_sticker_are_published(self):
        photo = [{"file_id": "PHOTO", "file_unique_id": "p", "width": 10, "height": 10}]
        await self.feed(comment(None, photo=photo, caption="Мой кот"))
        sticker = {"file_id": "STICKER", "file_unique_id": "s", "type": "regular",
                   "width": 10, "height": 10, "is_animated": False, "is_video": False}
        await self.feed(comment(None, sticker=sticker))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))

        sent_photo = self.session.of(SendPhoto)
        self.assertEqual(len(sent_photo), 1)
        self.assertEqual(sent_photo[0].photo, "PHOTO")
        self.assertIn("Мой кот", sent_photo[0].caption)
        self.assertIn("tg://user?id=20", sent_photo[0].caption)
        self.assertEqual(len(self.session.of(SendSticker)), 1)
        # перед стикером — подпись с автором
        self.assertTrue(any("tg://user?id=20" in (m.text or "") for m in self.session.of(SendMessage)))

    async def test_nothing_published_on_wrong_answer(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{(p.correct + 1) % 3}", p.message_id))
        self.assertEqual(self.reposts(), [])

    async def test_spam_while_waiting_bans(self):
        await self.feed(comment("Привет"))
        await self.feed(comment("пиши мне в лс, покажу фото"))
        self.assertNotIn((GROUP, USER), self.mem.pending)
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertIsNone(bans[0].until_date)
        self.assertEqual(self.reposts(), [])

    async def test_unban_list_and_button(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{(p.correct + 1) % 3}", p.message_id))  # ошибся -> бан

        await self.feed(comment("/unban", user_id=ADMIN))
        listing = self.session.of(SendMessage)[-1]
        self.assertEqual(listing.chat_id, ADMIN)  # список банов — в личку админу
        button = listing.reply_markup.inline_keyboard[0][0]
        self.assertIn("Кто-то", button.text)  # имя того, кто ошибся с ответом
        self.assertEqual(button.callback_data, f"u:{GROUP}:{USER}")

        await self.feed(press(USER, button.callback_data, 555, chat_id=USER))  # не админ — нельзя
        self.assertEqual(self.session.of(UnbanChatMember), [])

        await self.feed(press(ADMIN, button.callback_data, 555, chat_id=ADMIN))
        unban = self.session.of(UnbanChatMember)[0]
        self.assertEqual((unban.chat_id, unban.user_id, unban.only_if_banned), (GROUP, USER, True))
        self.assertEqual(self.mem.active_bans(GROUP), {})
        self.assertEqual(self.session.of(EditMessageText)[-1].chat_id, ADMIN)

    async def test_old_unban_button_in_group(self):
        self.mem.record_ban(GROUP, USER, "Вася", None)
        await self.feed(press(ADMIN, f"u:{USER}", 555))  # кнопка из списка, присланного до обновления
        unban = self.session.of(UnbanChatMember)[0]
        self.assertEqual((unban.chat_id, unban.user_id), (GROUP, USER))

    async def test_expired_bans_are_hidden(self):
        self.mem.record_ban(GROUP, USER, "Вася", int(time.time()) - 1)
        self.mem.record_ban(GROUP, 30, "Спамер", None)
        self.assertEqual(list(self.mem.active_bans(GROUP)), [30])

    async def test_answers_callback(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.session.of(AnswerCallbackQuery))


    # ---------- защита ----------

    async def test_too_fast_answer_fails(self):
        await self.feed(comment("Привет"))
        p = self.mem.pending[(GROUP, USER)]  # без «чтения» — ответ мгновенный
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertFalse(self.mem.is_verified((GROUP, USER)))
        self.assertEqual(len(self.session.of(BanChatMember)), 1)

    async def test_fast_answer_ok_when_disabled(self):
        store = self.dp["store"]
        s = store.get(GROUP)
        s.speed = False
        store.save(GROUP, s)
        await self.feed(comment("Привет"))
        p = self.mem.pending[(GROUP, USER)]
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.mem.is_verified((GROUP, USER)))

    def dm(self, chat_id=ADMIN):
        return [m for m in self.session.of(SendMessage) if m.chat_id == chat_id]

    async def test_link_on_probation_goes_to_admin(self):
        await self.pass_captcha()
        await self.feed(comment("Нормальный комментарий"))
        deleted = len(self.session.of(DeleteMessage))
        await self.feed(comment("смотри t.me/my_channel",
                                entities=[{"type": "url", "offset": 7, "length": 15}]))
        self.assertEqual(len(self.session.of(DeleteMessage)), deleted + 1)
        self.assertEqual(self.session.of(BanChatMember), [])
        copy, card = self.dm()
        self.assertIn("t.me/my_channel", copy.text)
        self.assertIn("Пускаем", card.text)
        self.assertEqual([b.text for b in card.reply_markup.inline_keyboard[0]], ["✅ Пустить", "🚫 В бан"])

        # вторая ссылка, пока админ думает, — убирается без новой карточки
        await self.feed(comment("ещё t.me/my_channel", entities=[{"type": "url", "offset": 4, "length": 15}]))
        self.assertEqual(len(self.dm()), 2)

        ban = card.reply_markup.inline_keyboard[0][1].callback_data
        await self.feed(press(USER, ban, 555))  # не админ
        self.assertEqual(self.session.of(BanChatMember), [])
        await self.feed(press(ADMIN, ban, 555))
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertIsNone(bans[0].until_date)
        self.assertFalse(self.mem.is_verified((GROUP, USER)))
        self.assertIn("в бан", self.session.of(EditMessageText)[-1].text)
        self.assertEqual(self.mem.reviews, {})

    async def test_admin_approves_link(self):
        await self.pass_captcha()
        await self.feed(comment("заходи @my_channel", entities=[{"type": "mention", "offset": 7, "length": 11}]))
        card = self.dm()[-1]
        before = len(self.reposts())
        await self.feed(press(ADMIN, card.reply_markup.inline_keyboard[0][0].callback_data, 555))
        posts = self.reposts()[before:]
        posts = [m for m in posts if m.chat_id == GROUP]
        self.assertEqual(len(posts), 1)
        self.assertIn("@my_channel", posts[0].text)
        self.assertEqual(posts[0].reply_parameters.message_id, THREAD_ROOT)
        self.assertEqual(self.session.of(BanChatMember), [])
        self.assertFalse(self.mem.on_probation((GROUP, USER)))  # админ поручился
        self.assertIn("пустить", self.session.of(EditMessageText)[-1].text)

        # повторное нажатие — уже решено
        await self.feed(press(ADMIN, card.reply_markup.inline_keyboard[0][0].callback_data, 555))
        self.assertIn("решили", self.session.of(AnswerCallbackQuery)[-1].text)

    async def test_review_card_in_chat_when_admin_unreachable(self):
        self.session.blocked.add(ADMIN)
        await self.pass_captcha()
        await self.feed(comment("смотри t.me/my_channel", entities=[{"type": "url", "offset": 7, "length": 15}]))
        card = [m for m in self.session.of(SendMessage) if m.chat_id == GROUP][-1]
        self.assertNotIn("t.me", card.text)  # всем в чате ссылку не показываем
        self.assertEqual(card.reply_parameters.message_id, THREAD_ROOT)
        show = card.reply_markup.inline_keyboard[0][0].callback_data
        await self.feed(press(ADMIN, show, 555))
        self.assertIn("t.me/my_channel", self.session.of(AnswerCallbackQuery)[-1].text)
        self.assertEqual(self.session.of(BanChatMember), [])

    async def test_spam_on_probation_bans(self):
        await self.pass_captcha()
        await self.feed(comment("пиши мне в лс"))
        self.assertEqual(len(self.session.of(BanChatMember)), 1)
        self.assertEqual(self.dm(), [])

    async def test_hidden_link_text_on_probation(self):
        await self.pass_captcha()
        await self.feed(comment("тут 𝐭.𝐦𝐞/𝐤𝐚𝐧𝐚𝐥 всё"))  # без entity, жирными буквами
        self.assertEqual(len(self.dm()), 2)

    async def test_link_allowed_after_probation(self):
        await self.pass_captcha()
        self.mem.probation[(GROUP, USER)] = time.time() - 1
        await self.feed(comment("https://example.com", entities=[{"type": "url", "offset": 0, "length": 19}]))
        self.assertEqual(self.session.of(BanChatMember), [])

    async def test_link_in_held_comment_is_not_published(self):
        await self.feed(comment("глянь тут: https://x.com/abc",
                                entities=[{"type": "url", "offset": 11, "length": 17}]))
        await self.feed(comment("и просто текст"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        posts = [m for m in self.reposts() if m.chat_id == GROUP]
        self.assertEqual(len(posts), 1)
        self.assertIn("и просто текст", posts[0].text)
        self.assertIn("админам", self.session.of(AnswerCallbackQuery)[-1].text)
        copy, card = self.dm()
        self.assertIn("https://x.com/abc", copy.text)

    async def test_cas_spammer_is_banned_without_captcha(self):
        self.cas_banned.return_value = True
        await self.feed(comment("Привет"))
        self.assertEqual(len(self.session.of(BanChatMember)), 1)
        self.assertNotIn((GROUP, USER), self.mem.pending)
        self.assertEqual(self.session.of(SendMessage), [])

    async def test_cas_disabled(self):
        self.cas_banned.return_value = True
        store = self.dp["store"]
        s = store.get(GROUP)
        s.cas = False
        store.save(GROUP, s)
        await self.feed(comment("Привет"))
        self.assertEqual(self.session.of(BanChatMember), [])
        self.cas_banned.assert_not_called()

    async def test_spam_bio_is_banned(self):
        self.session.bios[USER] = "🔞 Мои горячие фото в канале"
        await self.feed(comment("Привет"))
        self.assertEqual(len(self.session.of(BanChatMember)), 1)
        self.assertEqual(self.session.of(SendMessage), [])

    async def test_guard_menu_toggles(self):
        await self.feed(comment("/zina", user_id=ADMIN))
        status = self.session.of(SendMessage)[-1]
        self.assertEqual(status.reply_markup.inline_keyboard[0][0].callback_data, f"g:{GROUP}:menu")

        await self.feed(press(USER, "g:t:cas", 555))  # не админ, старая кнопка в группе
        await self.feed(press(USER, f"g:{GROUP}:t:cas", 555, chat_id=USER))  # не админ, в личке
        self.assertTrue(self.dp["store"].get(GROUP).cas)

        await self.feed(press(ADMIN, f"g:{GROUP}:menu", 555, chat_id=ADMIN))
        menu = self.session.of(EditMessageText)[-1]
        self.assertEqual(menu.chat_id, ADMIN)
        self.assertIn("Защита", menu.text)
        await self.feed(press(ADMIN, f"g:{GROUP}:t:cas", 555, chat_id=ADMIN))
        self.assertFalse(self.dp["store"].get(GROUP).cas)
        button = self.session.of(EditMessageText)[-1].reply_markup.inline_keyboard[2][0]
        self.assertTrue(button.text.startswith("⬜️"))

        # настройка пережила перезапуск
        self.assertFalse(Storage(f"{self.tmp.name}/z.db").get(GROUP).cas)

    async def test_verified_survives_restart(self):
        await self.pass_captcha()
        await self.feed(comment("Привет", user_id=30))
        p = self.mem.pending[(GROUP, 30)]
        p.sent_at -= 10
        await self.feed(press(30, f"z:30:{p.correct}", p.message_id))
        self.mem.unverify((GROUP, 30))  # забанили — проверку надо проходить заново

        after = Memory(Storage(f"{self.tmp.name}/z.db"))  # бот перезапустился
        self.assertTrue(after.is_verified((GROUP, USER)))
        self.assertTrue(after.on_probation((GROUP, USER)))  # испытательный срок тоже помнит
        self.assertFalse(after.is_verified((GROUP, 30)))

        self.store.delete(GROUP)  # бота убрали из группы
        self.assertFalse(Memory(Storage(f"{self.tmp.name}/z.db")).is_verified((GROUP, USER)))


if __name__ == "__main__":
    unittest.main()
