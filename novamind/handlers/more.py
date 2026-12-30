"""PDF summary, secret whispers, content locks and anti-raid."""
import asyncio, html, logging, os, secrets, time
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from novamind.handlers import get_ctx
from novamind.handlers.extras import IST, MEDIA_LIMIT, _media_use, look
from novamind.handlers.group import _mute, data, is_admin, save

logger = logging.getLogger("novamind.more")
LOCKS = ("link", "sticker", "forward")
_whispers, _joins = {}, {}


async def pdf(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or not msg.document:
        return
    if chat.type != "private":
        reply = msg.reply_to_message
        tagged = f"@{context.bot.username}".lower() in (msg.caption or "").lower()
        if not tagged and not (reply and reply.from_user and reply.from_user.id == context.bot.id):
            return
    ctx, key = get_ctx(context), os.environ.get("GEMINI_API_KEY")
    if not key or "gemini" in ctx.config.ai_disabled_providers:
        return await msg.reply_text("PDF feature abhi set nahi hai.")
    if (msg.document.file_size or 0) > 5_000_000:
        return await msg.reply_text("5 MB tak ki PDF bhejo.")
    day = (datetime.now(IST).date(), user.id)
    if _media_use.get(day, 0) >= MEDIA_LIMIT:
        return await msg.reply_text("Aaj ki limit poori ho gayi.")
    _media_use[day] = _media_use.get(day, 0) + 1
    question = (msg.caption or "").replace(f"@{context.bot.username}", "").strip() or "Is PDF ki aasan Hinglish mein summary do."
    try:
        raw = bytes(await (await msg.document.get_file()).download_as_bytearray())
        answer = await asyncio.to_thread(look, raw, question, key, "application/pdf")
        if not answer:
            raise ValueError("empty")
    except Exception as exc:
        logger.warning("PDF failed: %s", type(exc).__name__)
        return await msg.reply_text("PDF padh nahi paaya, thodi der baad try karo.")
    ctx.repo.remember_exchange(chat.id, question, answer)
    await msg.reply_text(answer[:4000])


async def whisper(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type == "private":
        return await msg.reply_text("Whisper group mein use karo.")
    text = (msg.text.split(maxsplit=1) + [""])[1].strip()
    target = msg.reply_to_message.from_user if msg.reply_to_message else None
    if target:
        who, label = target.id, target.first_name
    else:
        head, _, text = text.partition(" ")
        who, label = head.lstrip("@").lower(), head
        if not head.startswith("@"):
            text = ""
    if not text or len(text) > 190:
        return await msg.reply_text("Usage: /whisper @username message (ya reply karke /whisper message), max 190 letters.")
    try:
        await msg.delete()  # otherwise everyone can read it
    except Exception:
        return await msg.reply_text("Bot ko delete permission do, warna whisper secret nahi rahega.")
    token = secrets.token_hex(6)
    _whispers[token] = (who, user.id, text)
    while len(_whispers) > 500:
        _whispers.pop(next(iter(_whispers)))
    await chat.send_message(f"🤫 {html.escape(user.first_name)} ka {html.escape(label)} ke liye secret message.",
                            parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Kholo", callback_data=f"w:{token}")]]))


async def open_whisper(update, context):
    q = update.callback_query
    item = _whispers.get(q.data[2:])
    if not item:
        return await q.answer("Ye message ab available nahi hai.", show_alert=True)
    who, sender, text = item
    mine = q.from_user.id in (sender, who) or (q.from_user.username or "").lower() == who
    await q.answer(text if mine else "Ye aapke liye nahi hai.", show_alert=True)


async def locks(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type == "private" or not await is_admin(chat, user.id):
        return await msg.reply_text("Ye sirf group admin kar sakta hai.")
    name = msg.text.split()[0][1:].split("@")[0].lower()
    arg = (msg.text.split() + [""])[1].lower()
    repo, key = get_ctx(context).repo, f"g:{chat.id}"
    g = await data(repo, key)
    if name == "antiraid" and arg in ("on", "off"):
        g["antiraid"] = arg == "on"
    elif name != "antiraid" and arg in LOCKS:
        g["locks"] = sorted(set(g.get("locks", [])) - {arg} | ({arg} if name == "lock" else set()))
    else:
        return await msg.reply_text("Usage: /lock link|sticker|forward, /unlock <same>, /antiraid on|off")
    await save(repo, key)
    await msg.reply_text("Ho gaya. Locked: " + (", ".join(g.get("locks", [])) or "kuch nahi"))


async def enforce(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not user or user.is_bot or chat.type == "private":
        return
    locked = (await data(get_ctx(context).repo, f"g:{chat.id}")).get("locks", [])
    found = {
        "sticker": bool(msg.sticker),
        "forward": bool(msg.forward_origin),
        "link": any(e.type in ("url", "text_link") for e in (*msg.entities, *msg.caption_entities)),
    }
    if any(found[k] for k in locked) and not await is_admin(chat, user.id):
        try:
            await msg.delete()
        except Exception as exc:
            logger.warning("Lock delete failed: %s", type(exc).__name__)


async def raid(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if not (await data(get_ctx(context).repo, f"g:{chat.id}")).get("antiraid"):
        return
    now = time.monotonic()
    recent = [j for j in _joins.get(chat.id, []) if now - j[0] < 60]
    recent += [(now, m.id) for m in msg.new_chat_members if not m.is_bot]
    _joins[chat.id] = recent
    if len(recent) >= 6:
        for _, uid in recent:
            try:
                await _mute(chat, uid, 30)
            except Exception as exc:
                logger.warning("Anti-raid mute failed: %s", type(exc).__name__)
        await chat.send_message("Anti-raid: ek saath bahut log aaye, naye members 30 minute ke liye mute hain. Admin check karein.")


def register_more_handlers(application):
    application.add_handler(CommandHandler("whisper", whisper))
    application.add_handler(CommandHandler(["lock", "unlock", "antiraid"], locks))
    application.add_handler(CallbackQueryHandler(open_whisper, pattern=r"^w:"))
    application.add_handler(MessageHandler(filters.Document.PDF, pdf))
    application.add_handler(MessageHandler(~filters.COMMAND & ~filters.StatusUpdate.ALL, enforce), group=3)
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, raid), group=4)
