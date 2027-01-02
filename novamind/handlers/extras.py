"""Fun tools, reactions, scheduled messages, voice notes and photos."""
import asyncio, base64, hashlib, io, json, logging, os, random, re, secrets, string
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import requests
from telegram.ext import CommandHandler, MessageHandler, filters

from novamind.ai.groq import SYSTEM_PROMPT, date_note
from novamind.handlers import get_ctx
from novamind.providers.catalog import STATIC_MODELS

logger = logging.getLogger("novamind.extras")
IST = timezone(timedelta(hours=5, minutes=30))
MEDIA_LIMIT = 15
_media_use = {}
_lock = asyncio.Lock()


def _args(msg):
    parts = (msg.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


async def qr(update, context):
    msg = update.effective_message
    upi = msg.text.split()[0].lower().startswith("/upiqr")
    data = _args(msg)
    if upi:
        if update.effective_chat.type != "private":
            return await msg.reply_text("UPI QR sirf private chat mein.")
        bits = data.split()
        if not bits or "@" not in bits[0] or (len(bits) > 1 and not bits[1].replace(".", "", 1).isdigit()):
            return await msg.reply_text("Usage: /upiqr name@bank [amount]")
        data = f"upi://pay?pa={quote(bits[0], safe='@')}&cu=INR" + (f"&am={bits[1]}" if len(bits) > 1 else "")
    if not data or len(data) > 1000:
        return await msg.reply_text("Usage: /qr <text ya link>")
    import segno  # made locally: nothing is sent to a QR website

    out = io.BytesIO()
    segno.make(data).save(out, kind="png", scale=8)
    out.seek(0)
    await msg.reply_photo(photo=out, caption="Payee ka naam app mein check karke hi pay karein." if upi else "QR ready")


def _styled(text, upper, lower):
    table = {c: chr(upper + i) for i, c in enumerate(string.ascii_uppercase)}
    table.update({c: chr(lower + i) for i, c in enumerate(string.ascii_lowercase)})
    return "".join(table.get(c, c) for c in text)


async def style(update, context):
    msg = update.effective_message
    text = _args(msg)[:200]
    if not text:
        return await msg.reply_text("Usage: /style <text>")
    fonts = [(0x1D400, 0x1D41A), (0x1D468, 0x1D482), (0x1D5D4, 0x1D5EE), (0x1D670, 0x1D68A), (0x1D4D0, 0x1D4EA)]
    await msg.reply_text("\n\n".join(_styled(text, u, l) for u, l in fonts))


async def my_id(update, context):
    u = update.effective_user
    await update.effective_message.reply_text(
        f"Name: {u.full_name}\nUsername: {'@' + u.username if u.username else '-'}\nID: {u.id}\nChat ID: {update.effective_chat.id}")


async def password(update, context):
    msg = update.effective_message
    if update.effective_chat.type != "private":
        return await msg.reply_text("Password sirf private chat mein banata hoon.")
    chars = string.ascii_letters + string.digits + "@#$%&*_-+="
    await msg.reply_text("".join(secrets.choice(chars) for _ in range(16)))


async def ship(update, context):
    msg = update.effective_message
    names = _args(msg).split()[:2]
    if len(names) == 1 and msg.reply_to_message:
        names.append(msg.reply_to_message.from_user.first_name)
    if len(names) < 2:
        return await msg.reply_text("Usage: /ship naam1 naam2")
    score = hashlib.sha256("|".join(sorted(n.lower() for n in names)).encode()).digest()[0] % 101
    await msg.reply_text(f"💘 {names[0]} + {names[1]} = {score}% (sirf mazak)")


async def _allowed(update):
    if update.effective_chat.type == "private":
        return True
    member = await update.effective_chat.get_member(update.effective_user.id)
    return member.status in ("administrator", "creator")


async def _load(repo, key):
    return json.loads(await repo.get_meta(key) or "[]")


async def react_cmd(update, context):
    msg, chat = update.effective_message, update.effective_chat
    choice = _args(msg).lower()
    if choice not in ("on", "off") or not await _allowed(update):
        return await msg.reply_text("Usage (group admin): /react on|off")
    repo = get_ctx(context).repo
    off = set(await _load(repo, "react_off"))
    off.discard(chat.id) if choice == "on" else off.add(chat.id)
    await repo.set_meta("react_off", json.dumps(sorted(off)))
    await msg.reply_text(f"Reactions {choice}.")


async def react(update, context):
    msg = update.effective_message
    if not msg or not msg.text:
        return
    text = msg.text.lower()
    asked = "react karo" in text or "react kar do" in text
    emoji = "👍" if asked else None
    for words, choice in (
        (("haha", "lol", "lmao", "😂", "🤣"), "😁"),
        (("thank", "shukriya", "dhanyavad", "love", "good morning", "good night"), "❤"),
        (("congrat", "badhai", "happy birthday"), "🎉"),
        (("mast", "sahi hai", "awesome", "kamaal", "zabardast"), "🔥"),
        (("sad", "dukhi", "miss you"), "😢"),
    ):
        if any(re.search(rf"(?<![a-z]){re.escape(w)}", text) for w in words):
            emoji = choice
            break
    if not emoji or (not asked and random.random() >= 0.6):
        return
    if update.effective_chat.id in await _load(get_ctx(context).repo, "react_off"):
        return
    target = msg.reply_to_message if asked and msg.reply_to_message else msg
    try:
        await target.set_reaction(emoji)
    except Exception as exc:
        logger.info("Reaction not set: %s", type(exc).__name__)


async def schedule(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if not await _allowed(update):
        return await msg.reply_text("Sirf group admin schedule kar sakta hai.")
    repo, arg = get_ctx(context).repo, _args(msg)
    async with _lock:
        jobs = await _load(repo, "schedules")
        mine = [j for j in jobs if j["chat"] == chat.id]
        head, _, rest = arg.partition(" ")
        if head == "off" and rest.isdigit() and 0 < int(rest) <= len(mine):
            jobs.remove(mine[int(rest) - 1])
            reply = "Schedule hata diya."
        else:
            try:
                at = datetime.strptime(head, "%H:%M").strftime("%H:%M")
            except ValueError:
                at = None
            if not at or not rest.strip():
                rows = "\n".join(f"{i}. {j['at']} - {j['text'][:60]}" for i, j in enumerate(mine, 1))
                return await msg.reply_text((rows + "\n\n" if rows else "") + "Usage: /schedule 09:00 Good morning\nHatane ke liye: /schedule off 1")
            if len(mine) >= 5:
                return await msg.reply_text("Ek chat mein max 5 schedule.")
            now = datetime.now(IST)
            jobs.append({"chat": chat.id, "at": at, "text": rest.strip()[:1000],
                         "last": now.date().isoformat() if at <= now.strftime("%H:%M") else ""})
            reply = f"Roz {at} (India time) par bhejunga."
        await repo.set_meta("schedules", json.dumps(jobs))
    await msg.reply_text(reply)


async def run_due(ctx, bot, now):
    async with _lock:
        jobs = await _load(ctx.repo, "schedules")
        changed = False
        for job in jobs:
            due = datetime.combine(now.date(), datetime.strptime(job["at"], "%H:%M").time(), IST)
            # Send up to 3 hours late (after a restart), never twice a day.
            if job["last"] != now.date().isoformat() and timedelta(0) <= now - due < timedelta(hours=3):
                job["last"], changed = now.date().isoformat(), True
                try:
                    await bot.send_message(job["chat"], job["text"])
                except Exception as exc:
                    logger.warning("Scheduled message failed: %s", type(exc).__name__)
        if changed:
            await ctx.repo.set_meta("schedules", json.dumps(jobs))


def start_ticker(application):
    async def loop():
        while True:
            try:
                ctx = get_ctx(SimpleNamespace(application=application))
                await run_due(ctx, application.bot, datetime.now(IST))
                from novamind.handlers.group import tick

                await tick(ctx, application.bot)
            except Exception as exc:
                logger.warning("Scheduler error: %s", type(exc).__name__)
            await asyncio.sleep(30)

    application.bot_data["ticker"] = asyncio.get_running_loop().create_task(loop())


def transcribe(audio, key):
    r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions", headers={"Authorization": f"Bearer {key}"},
                      files={"file": ("voice.ogg", audio)}, data={"model": "whisper-large-v3"}, timeout=60)
    r.raise_for_status()
    return r.json()["text"].strip()


def look(image, question, key, mime="image/jpeg"):
    body = {"contents": [{"parts": [{"text": question}, {"inline_data": {"mime_type": mime, "data": base64.b64encode(image).decode()}}]}]}
    for model in [m.model_id for m in STATIC_MODELS if m.provider == "gemini"]:  # verified free models only
        r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                          headers={"x-goog-api-key": key}, json=body, timeout=60)
        if r.status_code == 200:
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts).strip()
        logger.warning("Photo model %s: HTTP %s", model, r.status_code)
    return ""


async def media(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user:
        return
    if chat.type != "private":  # in groups only when addressed
        reply = msg.reply_to_message
        tagged = f"@{context.bot.username}".lower() in (msg.caption or "").lower()
        if not tagged and not (reply and reply.from_user and reply.from_user.id == context.bot.id):
            return
    ctx = get_ctx(context)
    voice = msg.voice
    key = os.environ.get("GROQ_API_KEY" if voice else "GEMINI_API_KEY")
    name = "groq" if voice else "gemini"
    if not key or name in ctx.config.ai_disabled_providers:
        return await msg.reply_text("Ye feature abhi set nahi hai.")
    day = (datetime.now(IST).date(), user.id)
    if _media_use.get(day, 0) >= MEDIA_LIMIT:
        return await msg.reply_text("Aaj ki voice/photo limit poori ho gayi.")
    item = voice or msg.photo[-1]
    if (item.file_size or 0) > 5_000_000 or (voice and voice.duration > 120):
        return await msg.reply_text("2 minute tak ka voice ya chhoti photo bhejo.")
    _media_use[day] = _media_use.get(day, 0) + 1
    try:
        data = bytes(await (await item.get_file()).download_as_bytearray())
        if voice:
            said = await asyncio.to_thread(transcribe, data, key)
            result = await ctx.ai.complete([{"role": "system", "content": SYSTEM_PROMPT + date_note()}, {"role": "user", "content": said}], user_id=user.id)
            answer = result.text
        else:
            question = (msg.caption or "").replace(f"@{context.bot.username}", "").strip() or "Is photo ko aasan Hinglish mein samjhao."
            said, answer = question, await asyncio.to_thread(look, data, question, key)
        if not answer:
            raise ValueError("empty")
    except Exception as exc:
        logger.warning("Media failed: %s", type(exc).__name__)
        return await msg.reply_text(f"{'Voice note' if voice else 'Photo'} samajh nahi paaya, thodi der baad dobara bhejo.")
    ctx.repo.remember_exchange(chat.id, said, answer)
    await msg.reply_text(answer[:4000])


def register_extra_handlers(application):
    for names, fn in ((["qr", "upiqr"], qr), ("style", style), ("id", my_id), ("password", password),
                      ("ship", ship), ("react", react_cmd), ("schedule", schedule)):
        application.add_handler(CommandHandler(names, fn))
    application.add_handler(MessageHandler(filters.VOICE | filters.PHOTO, media))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, react), group=1)
