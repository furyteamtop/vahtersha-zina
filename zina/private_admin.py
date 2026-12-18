"""Режим одного чата: команды — в личке, модерация — в группе."""

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import MenuButtonCommands, BotCommandScopeAllChatAdministrators, BotCommandScopeAllPrivateChats


async def configure_menu(bot: Bot, commands: list) -> None:
    await bot.delete_my_commands(scope=BotCommandScopeAllChatAdministrators())
    await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def allowed(bot: Bot, group_id: int, user_id: int, *, unban: bool) -> bool:
    try:
        member = await bot.get_chat_member(group_id, user_id)
    except TelegramAPIError:
        return False
    return member.status == ChatMemberStatus.CREATOR or (
        member.status == ChatMemberStatus.ADMINISTRATOR
        and (not unban or member.can_restrict_members)
    )


async def restrict(handler, update, data):
    group_id = data['cfg'].private_group_id
    cb = update.callback_query
    message = cb.message if cb else update.event
    chat = getattr(message, 'chat', None)
    if not chat:
        return
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and chat.id == group_id:
        if cb and not (cb.data or '').startswith('z:'):
            return
        return await handler(update, data)
    if chat.type != ChatType.PRIVATE or not (update.message or cb):
        return
    if cb and not (cb.data or '').startswith('u:'):
        return
    user = update.event.from_user
    if not user or chat.id != user.id:
        return
    if not await allowed(data['bot'], group_id, user.id, unban=bool(cb)):
        if cb:
            await cb.answer('Для разбана нужны права блокировки участников.', show_alert=True)
        else:
            await message.answer('Управление доступно только администраторам группы.')
        return
    data['target_group'] = group_id
    return await handler(update, data)
