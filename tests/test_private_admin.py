import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.methods import DeleteMessage, GetChatMember, SendMessage, UnbanChatMember
from aiogram.types import Update

from tests.test_flow import ADMIN, GROUP, USER, FakeSession, comment, press
from zina import private_admin
from zina.config import Config, load_config
from zina.handlers import router
from zina.storage import Memory, Storage


class Session(FakeSession):
    admin = True
    restrict = True

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetChatMember):
            self.calls.append(method)
            if method.chat_id != GROUP:
                raise AssertionError('Проверять права нужно в группе')
            admin = method.user_id == bot.id or (self.admin and method.user_id == ADMIN)
            return SimpleNamespace(status='administrator' if admin else 'member',
                                   can_restrict_members=self.restrict, can_delete_messages=True)
        return await super().make_request(bot, method, timeout)


def dm(text, user=ADMIN):
    return comment(text, user_id=user, chat={'id': user, 'type': 'private'})


def unban():
    data = press(ADMIN, f'u:{USER}', 555).model_dump(by_alias=True, exclude_none=True)
    data['callback_query']['message']['chat'] = {'id': ADMIN, 'type': 'private'}
    return Update.model_validate(data)


class PrivateTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = Session()
        self.bot = Bot('42:TEST', session=self.session)
        self.mem = Memory()
        self.store = Storage(f'{tmp.name}/z.db')
        cfg = Config('x', 60, 15, '', private_group_id=GROUP)
        self.dp = Dispatcher(cfg=cfg, mem=self.mem, store=self.store)
        self.dp.update.outer_middleware(private_admin.restrict)
        self.dp.include_router(router)
        self.addCleanup(setattr, router, '_parent_router', None)

    async def feed(self, update):
        await self.dp.feed_update(self.bot, update)

    async def test_commands_use_group_and_reply_in_private(self):
        for text in ['/start', '/zina', '/addword test', '/words', '/channels off', '/delword test']:
            await self.feed(dm(text))
        sent = self.session.of(SendMessage)
        self.assertEqual([m.chat_id for m in sent], [ADMIN] * 6)
        self.assertIn('test', sent[3].text)
        self.assertFalse(self.store.get(GROUP).block_channels)
        self.assertEqual(self.store.get(GROUP).words, [])

    async def test_revoked_access(self):
        await self.feed(dm('/addword test'))
        self.session.admin = False
        await self.feed(dm('/delword test'))
        await self.feed(dm('/words', USER))
        self.assertEqual(self.store.get(GROUP).words, ['test'])
        self.assertNotIn('test', self.session.of(SendMessage)[-1].text)

    async def test_no_public_settings_or_other_groups(self):
        await self.feed(comment('/addword test', user_id=ADMIN))
        await self.feed(comment('hello', chat={'id': GROUP - 1, 'type': 'supergroup'}))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)
        self.assertFalse(self.session.of(SendMessage))
        self.assertEqual(self.store.get(GROUP).words, [])

    async def test_captcha_stays_in_group(self):
        await self.feed(comment('hello'))
        p = self.mem.pending[(GROUP, USER)]
        await self.feed(press(USER, f'z:{USER}:{p.correct}', p.message_id))
        self.assertTrue(self.mem.is_verified((GROUP, USER)))

    async def test_unban_rechecks_restriction_rights_and_list(self):
        self.mem.record_ban(GROUP, USER, 'Вася', None)
        await self.feed(dm('/unban'))
        self.session.restrict = False
        await self.feed(unban())
        self.assertFalse(self.session.of(UnbanChatMember))
        self.session.restrict = True
        await self.feed(unban())
        await self.feed(unban())
        self.assertEqual([m.chat_id for m in self.session.of(UnbanChatMember)], [GROUP])

    async def test_invalid_group_does_not_enable_public_mode(self):
        with patch('zina.config._load_dotenv'), patch.dict('os.environ', {
            'BOT_TOKEN': '42:' + 'x' * 32, 'PRIVATE_GROUP_ID': '123',
        }):
            with self.assertRaises(SystemExit):
                load_config()
