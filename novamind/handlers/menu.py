"""Separate "/" menus for private chats and groups, replacing any stale lists."""
import logging

from telegram import (BotCommandScopeAllChatAdministrators, BotCommandScopeAllGroupChats,
                      BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeChatAdministrators,
                      BotCommandScopeDefault)

from novamind.handlers.group import GROUP_COMMANDS, PERSONAL_COMMANDS

logger = logging.getLogger("novamind.menu")
PRIVATE_ONLY = {*PERSONAL_COMMANDS, "upiqr", "password"} - {"afk"}
GROUP_ONLY = {*GROUP_COMMANDS, "whisper", "lock", "unlock", "antiraid"}
_cleaned = set()


async def _clear(bot, scope):
    # A language-specific list wins over the plain one, so remove those too.
    for code in (None, "en", "hi"):
        try:
            await bot.delete_my_commands(scope=scope, language_code=code)
        except Exception as exc:
            logger.warning("Could not clear a command list: %s", type(exc).__name__)


async def set_menus(bot, commands):
    for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats(),
                  BotCommandScopeAllGroupChats(), BotCommandScopeAllChatAdministrators()):
        await _clear(bot, scope)
    await bot.set_my_commands(commands)
    await bot.set_my_commands([c for c in commands if c.command not in GROUP_ONLY], scope=BotCommandScopeAllPrivateChats())
    await bot.set_my_commands([c for c in commands if c.command not in PRIVATE_ONLY], scope=BotCommandScopeAllGroupChats())


async def clean_group(bot, chat_id):
    """Lists set for one particular group override the shared ones; remove them once per start."""
    if chat_id not in _cleaned:
        _cleaned.add(chat_id)
        await _clear(bot, BotCommandScopeChat(chat_id))
        await _clear(bot, BotCommandScopeChatAdministrators(chat_id))
