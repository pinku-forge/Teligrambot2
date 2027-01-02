"""Handlers for normal users: /start, /help, /reset, /model, /image, /imagine and AI chat."""
from __future__ import annotations

import asyncio
from functools import partial
from datetime import datetime, timezone
import logging
import re
from typing import Any, List

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, filters

from novamind.ai.groq import SYSTEM_PROMPT, date_note, fetch_image
from novamind.ai.images import create_image, enhance_prompt, failure_message
from novamind.handlers.group import is_admin, persona
from novamind.chat_context import GROUP_NOTE, label, script_note
from novamind.ai.text import IDENTITY_Q, clean_latex, fix_identity, split_message
from novamind.db.client import DatabaseError
from novamind.handlers import AppContext, get_ctx
from novamind.providers.types import AIResult, UserPref
from novamind.search.service import ANSWER, FAILED, SearchOutcome

try:  # python-telegram-bot >= 20.8
    from telegram import LinkPreviewOptions
except ImportError:  # pragma: no cover - older library versions
    LinkPreviewOptions = None

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "NovaMind AI - commands:\n\n"
    "/image <description> - generate an image\n"
    "/search <question> - search the live web (I also do this automatically for news, scores, "
    "weather, prices and other current topics)\n"
    "/translate <text> - translate (Hindi/English or any language)\n"
    "/summary <text> - short summary\n"
    "/explain <topic> - simple explanation\n"
    "/quiz <topic> - 5-question quiz\n"
    "/write <request> - captions, bios, messages, applications\n"
    "/truth /dare /wyr /roast /ship /poll - group fun\n"
    "/qr /upiqr /style /id /password - tools\n"
    "/schedule 09:00 <message> - daily message\n"
    "/react on|off - emoji reactions\n"
    "Group: /rules /setrules /welcome /warn /mute /unmute /kick /ban /filter /filters /stopfilter /antispam /captcha /report /top /tagall\n"
    "/whisper /lock /unlock /antiraid - group; send a PDF for a summary (it goes to Google)\n"
    "/setwelcome /setbye <message> (use {name} and {group}), /welcome /goodbye on|off - group admin\n"
    "Personal: /mode /lang /remember /forget /mydata /afk /remind /sticker\n"
    "Voice note or photo - I can understand them (voice is sent to Groq, photos to Google; do not send ID or bank photos)\n"
    "/reset - clear my memory of this chat\n"
    "/model - see or change the AI model (try /model smart)\n"
    "/model fallback on|off|status - switch to another free model when yours is temporarily unavailable\n"
    "/models - list the free AI models available right now\n"
    "/help - show this message\n\n"
    "Just send any message to chat with me. "
    "In groups, mention me or reply to my message."
)


# --------------------------------------------------------------------------- helpers
async def send_long_message(message: Any, text: str) -> None:
    """Send text in chunks (Telegram's limit is 4096 chars); fall back to plain text if the
    Markdown is malformed."""
    for chunk in split_message(text):
        try:
            await message.reply_text(chunk, parse_mode="Markdown")
        except Exception:
            await message.reply_text(chunk)


async def keep_typing(chat: Any, action: str, stop: asyncio.Event) -> None:
    """Keep the 'typing...' indicator alive while we wait for the API."""
    while not stop.is_set():
        try:
            await chat.send_action(action)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


async def _persist_exchange(ctx: AppContext, chat_id: int, user_id: int, text: str, reply: str) -> None:
    try:
        await ctx.repo.persist_exchange(chat_id, user_id, text, reply)
    except DatabaseError as exc:
        logger.warning("Could not save the conversation (%s); it stays in memory only.", type(exc).__name__)


async def _bump(ctx: AppContext, counter: str) -> None:
    try:
        await ctx.repo.incr_counter(counter)
    except DatabaseError as exc:
        logger.warning("Could not update counter '%s' (%s)", counter, type(exc).__name__)


async def _touch(ctx: AppContext, user_id: int) -> None:
    try:
        await ctx.repo.touch_user(user_id)
    except DatabaseError as exc:
        logger.warning("Could not record user (%s)", type(exc).__name__)


async def _history(ctx: AppContext, chat_id: int) -> List[dict]:
    try:
        return await ctx.repo.get_history(chat_id)
    except DatabaseError as exc:
        logger.warning("History unavailable (%s); continuing without stored context.", type(exc).__name__)
        return []


async def _pref(ctx: AppContext, user_id: int) -> UserPref:
    """The user's own model preference (per Telegram user id). Falls back to the default on DB trouble."""
    try:
        return await ctx.repo.get_user_pref(user_id) or UserPref()
    except DatabaseError as exc:
        logger.warning("Model preference unavailable (%s); using the default.", type(exc).__name__)
        return UserPref()


# --------------------------------------------------------------------------- commands
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = get_ctx(context)
    msg = update.effective_message
    user = update.effective_user
    if msg is None or user is None:
        return
    ctx.spawn(_touch(ctx, user.id), "touch-user")
    name = user.first_name or "there"
    await msg.reply_text(f"Hello {name}! I am NovaMind AI. Ask me anything.\n\n" + HELP_TEXT)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if msg is not None:
        await msg.reply_text(HELP_TEXT)


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = get_ctx(context)
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    if chat.type in ("group", "supergroup") and not await is_admin(chat, update.effective_user.id):
        await msg.reply_text("Group ki chat memory sirf admin reset kar sakta hai.")
        return
    try:
        await ctx.repo.clear_history(chat.id)
    except DatabaseError as exc:
        logger.warning("Reset could not delete stored history (%s)", type(exc).__name__)
        await msg.reply_text(
            "I cleared my short-term memory, but couldn't delete the saved copy right now. "
            "Please try /reset again in a minute."
        )
        return
    await msg.reply_text("Memory cleared. Fresh start!")


# --------------------------------------------------------------------------- chat
def _no_preview() -> dict:
    """Keyword arguments that stop Telegram from expanding link previews."""
    if LinkPreviewOptions is not None:
        return {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
    return {"disable_web_page_preview": True}


async def send_sources(message: Any, outcome: SearchOutcome) -> None:
    """Send the clickable source list (HTML links built from real search results)."""
    if not outcome.sources_html:
        return
    try:
        await message.reply_text(outcome.sources_html, parse_mode="HTML", **_no_preview())
    except Exception:
        try:
            await message.reply_text(outcome.sources_plain, **_no_preview())
        except Exception:
            await message.reply_text(outcome.sources_plain)


async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config = get_ctx(context).config
    msg = update.message
    if not msg or not msg.text:
        return
    text = msg.text

    # In groups: only answer when mentioned or when someone replies to the bot.
    if msg.chat.type in ("group", "supergroup"):
        bot_username = context.bot.username
        mentioned = bool(bot_username) and f"@{bot_username}".lower() in text.lower()
        replied = bool(
            msg.reply_to_message
            and msg.reply_to_message.from_user
            and msg.reply_to_message.from_user.id == context.bot.id
        )
        if not (mentioned or replied):
            return
        if bot_username:
            text = re.sub(re.escape(f"@{bot_username}"), "", text, flags=re.IGNORECASE)
        text = text.strip()
        if not text:
            return

    await _respond(update, context, text[: config.max_input_chars])


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/search <question>: always runs a live web search."""
    ctx = get_ctx(context)
    msg = update.effective_message
    if msg is None:
        return
    question = " ".join(context.args or []).strip()
    if not question:
        await msg.reply_text("Usage: /search <question>\nExample: /search today's India vs Australia score")
        return
    if ctx.search is None or not ctx.search.enabled:
        await msg.reply_text("Live web search isn't enabled on this bot.")
        return
    await _respond(update, context, question[: ctx.config.max_input_chars], force_search=True)


async def _respond(update: Update, context: Any, text: str, *, force_search: bool = False) -> None:
    ctx = get_ctx(context)
    config = ctx.config
    msg = update.message or update.effective_message
    user = update.effective_user
    chat_obj = update.effective_chat
    if msg is None or user is None or chat_obj is None:
        return
    user_id, chat_id = user.id, chat_obj.id

    if ctx.too_fast(user_id, "chat", config.chat_cooldown):
        await msg.reply_text("Thoda slow, ek ek karke bhejo.")
        return

    history = await _history(ctx, chat_id)
    # In groups the model and the saved history need to know who said what.
    said, group_note = text, ""
    if chat_obj.type in ("group", "supergroup"):
        quoted = msg.reply_to_message
        author = quoted.from_user if quoted else None
        said = label(text, user.first_name, "you (the bot)" if author and author.id == context.bot.id else getattr(author, "first_name", ""),
                     (getattr(quoted, "text", None) or getattr(quoted, "caption", None) or "") if quoted else "")
        group_note = GROUP_NOTE
    pref = await _pref(ctx, user_id)

    outcome = None
    ai: AIResult = AIResult()
    stop = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(msg.chat, ChatAction.TYPING, stop))
    try:
        if ctx.search is not None and ctx.search.enabled:
            outcome = await ctx.search.handle(
                text, history, user_id=user_id, chat_id=chat_id, pref=pref, force=force_search
            )
        if outcome is None or outcome.kind not in (ANSWER, FAILED):
            messages = [{"role": "system", "content": SYSTEM_PROMPT + date_note() + group_note + script_note(text) + await persona(ctx.repo, user_id, chat_obj.type == "private")}] + history
            messages.append({"role": "user", "content": said})
            if ctx.ai is None:
                ai = AIResult(error="No AI provider is configured.")
            else:
                ai = await ctx.ai.complete(messages, user_id=user_id, pref=pref)
    finally:
        stop.set()
        await typing_task

    # Live search was needed but could not be completed: say so, never guess.
    if outcome is not None and outcome.kind == FAILED:
        ctx.spawn(_bump(ctx, "errors"), "count-error")
        await msg.reply_text(outcome.text)
        await send_sources(msg, outcome)
        return

    searched = outcome is not None and outcome.kind == ANSWER
    notice = ""
    if searched:
        reply = outcome.text
        notice = outcome.notice
    elif ai.text is None:
        ctx.spawn(_bump(ctx, "errors"), "count-error")
        await msg.reply_text(ai.error or "Something went wrong. Please try again.")
        return
    else:
        reply = ai.text
        notice = ai.notice or ""

    # Remember the exchange: RAM now, database in the background (never delays the reply).
    ctx.repo.remember_exchange(chat_id, said, reply)
    ctx.spawn(_persist_exchange(ctx, chat_id, user_id, said, reply), "persist-exchange")

    suffix = f"\n\n{notice}" if notice else ""
    if searched:
        # No identity rewriting here: search answers may legitimately mention other companies.
        await send_long_message(msg, clean_latex(reply) + suffix)
        await send_sources(msg, outcome)
        return
    if IDENTITY_Q.search(text):
        reply = fix_identity(reply)
    await send_long_message(msg, clean_latex(reply) + suffix)


TASKS = {
    "translate": (
        "<language (optional)> <text>",
        "Translate the text. If it starts with a target language name, use that language; otherwise translate "
        "Hindi to English, and English or Hinglish to Hindi. Reply with the translation only.",
    ),
    "summary": ("<text>", "Summarise the text in a few short bullet points, in the same language as the text."),
    "explain": ("<topic>", "Explain this topic very simply in easy Hinglish with one everyday example."),
    "quiz": (
        "<topic>",
        "Make a 5-question multiple-choice quiz on this topic, options A-D. Do not reveal the answers yet; "
        "ask the user to reply with them, then check them.",
    ),
    "write": ("<what to write>", "Write what the user asks for (caption, bio, message, application), ready to copy."),
    "truth": ("", "Give one fun, clean truth question for a friends group, in Hinglish."),
    "dare": ("", "Give one safe, harmless, clean dare that can be done in a chat group, in Hinglish."),
    "wyr": ("", "Give one fun 'would you rather' question in Hinglish with two options."),
    "roast": ("<name>", "Write a short roast of this person in Hinglish, as sharp as the style asked for. No slurs, no abuse, nothing about body, caste, religion, gender, family or other personal traits."),
    "poll": ("<topic>", "Make a poll about this topic. Reply with exactly 5 plain lines: the question, then 4 short options. No numbering."),
}


async def task_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/translate, /summary, /explain, /quiz and /write. Works on typed text or a replied-to message."""
    ctx = get_ctx(context)
    msg = update.effective_message
    user = update.effective_user
    chat_obj = update.effective_chat
    if msg is None or user is None or chat_obj is None or not msg.text:
        return
    parts = msg.text.split(maxsplit=1)
    name = parts[0][1:].split("@")[0].lower()
    usage, instruction = TASKS[name]
    text = parts[1].strip() if len(parts) > 1 else ""
    quoted = msg.reply_to_message
    if quoted is not None:
        original = quoted.text or quoted.caption or ""
        text = f"{text}\n\n{original}".strip() if original else text
    if name == "roast" and quoted is not None and quoted.from_user is not None:
        text = f"{quoted.from_user.first_name}. Style asked: {parts[1] if len(parts) > 1 else 'normal'}"
    if not text and not usage:
        text = name
    if not text:
        await msg.reply_text(f"Usage: /{name} {usage}\nYa kisi message pe reply karke /{name} bhejo.")
        return
    if ctx.too_fast(user.id, "chat", ctx.config.chat_cooldown):
        await msg.reply_text("Thoda slow, ek ek karke bhejo.")
        return
    if ctx.ai is None:
        await msg.reply_text("No AI provider is configured.")
        return
    text = text[: ctx.config.max_input_chars]
    messages = [
        {"role": "system", "content": f"{SYSTEM_PROMPT}{date_note()} Current task: {instruction}"},
        {"role": "user", "content": text},
    ]
    stop = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(msg.chat, ChatAction.TYPING, stop))
    try:
        ai = await ctx.ai.complete(messages, user_id=user.id, pref=await _pref(ctx, user.id))
    finally:
        stop.set()
        await typing_task
    if ai.text is None:
        await msg.reply_text(ai.error or "Something went wrong. Please try again.")
        return
    # Keep it in chat memory so follow-ups (such as quiz answers) work.
    remembered = f"/{name} {text}"
    ctx.repo.remember_exchange(chat_obj.id, remembered, ai.text)
    ctx.spawn(_persist_exchange(ctx, chat_obj.id, user.id, remembered, ai.text), "persist-exchange")
    if name == "poll":
        lines = [line.strip() for line in ai.text.splitlines() if line.strip()]
        if len(lines) >= 3:
            await msg.reply_poll(lines[0][:300], [line[:100] for line in lines[1:5]])
            return
    await send_long_message(msg, clean_latex(ai.text) + (f"\n\n{ai.notice}" if ai.notice else ""))


_image_usage: dict = {}


async def generate_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = get_ctx(context)
    config = ctx.config
    msg = update.effective_message
    user = update.effective_user
    if msg is None or user is None:
        return

    prompt = " ".join(context.args or []).strip()
    if not prompt:
        await msg.reply_text("Please provide a description. Example: /image a cat riding a bicycle")
        return
    prompt = prompt[:500]

    if ctx.too_fast(user.id, "image", config.image_cooldown):
        await msg.reply_text("Ek image ke baad thoda ruko, phir dobara try karo.")
        return

    # Per-user daily limit (kept in memory; the admin is exempt; 0 means no limit).
    today = datetime.now(timezone.utc).date()
    if _image_usage.get("day") != today:
        _image_usage.clear()
        _image_usage["day"] = today
    counted = bool(config.image_daily_limit) and user.id != config.admin_id
    if counted:
        if _image_usage.get(user.id, 0) >= config.image_daily_limit:
            await msg.reply_text(f"Aaj ki image limit ({config.image_daily_limit}) poori ho gayi. Kal try karo.")
            return
        _image_usage[user.id] = _image_usage.get(user.id, 0) + 1

    status = await msg.reply_text("Generating image, please wait...")
    stop = asyncio.Event()
    action_task = asyncio.create_task(keep_typing(msg.chat, ChatAction.UPLOAD_PHOTO, stop))
    try:
        detailed = await enhance_prompt(ctx.ai, prompt, user.id)
        image_bytes, error = await asyncio.to_thread(
            create_image, detailed, config, getattr(ctx.ai, "tracker", None),
            partial(fetch_image, attempts=1, timeout=20.0), asyncio.get_running_loop()
        )
    finally:
        stop.set()
        await action_task

    if error or not image_bytes:
        if counted:
            _image_usage[user.id] -= 1
        logger.warning("Image generation failed: %s", error)
        ctx.spawn(_bump(ctx, "errors"), "count-error")
        await status.edit_text(failure_message(error))
        return

    try:
        await msg.reply_photo(photo=image_bytes, caption=prompt[:1000])
    except Exception as exc:
        logger.warning("Sending the image failed: %s", type(exc).__name__)
        await status.edit_text("I generated the image but couldn't send it. Please try again.")
        return
    ctx.spawn(_bump(ctx, "images"), "count-image")
    try:
        await status.delete()
    except Exception:
        pass


def register_user_handlers(application: Any) -> None:
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("reset", reset_cmd))
    application.add_handler(CommandHandler("search", search_cmd))
    application.add_handler(CommandHandler(["image", "imagine"], generate_image))
    application.add_handler(CommandHandler(list(TASKS), task_cmd))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
