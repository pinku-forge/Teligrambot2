"""Group management plus personal settings, reminders, stickers and broadcast."""
import asyncio, html, io, json, logging, re, time
from datetime import datetime, timedelta

from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from novamind.handlers import get_ctx

logger = logging.getLogger("novamind.group")
_cache, _saved, _flood, _captcha = {}, {}, {}, {}
_lock = asyncio.Lock()
MODES = {"chill": "Be relaxed and friendly.", "savage": "Be witty and teasing, never abusive.", "topper": "Explain like a top student: precise and structured."}
LANGS = {"hindi": "Hindi", "odia": "Odia", "english": "English"}


async def data(repo, key):
    if key not in _cache:
        loaded = json.loads(await repo.get_meta(key) or "{}")
        _cache.setdefault(key, loaded)  # another chat may have loaded it while we waited
    return _cache[key]


async def save(repo, key):
    _saved[key] = time.monotonic()
    await repo.set_meta(key, json.dumps(_cache[key]))


async def persona(repo, user_id, private=False):
    u = await data(repo, f"u:{user_id}")
    extra = [MODES.get(u.get("mode"), "")]
    if u.get("lang") in LANGS:
        extra.append(f"Reply in {LANGS[u['lang']]}.")
    if private and u.get("notes"):  # personal notes never reach group replies
        extra.append("Facts the user asked you to remember: " + "; ".join(u["notes"]))
    return " " + " ".join(e for e in extra if e)


def _arg(msg):
    parts = (msg.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _cmd(msg):
    return msg.text.split()[0][1:].split("@")[0].lower()


async def is_admin(chat, user_id):
    return (await chat.get_member(user_id)).status in ("administrator", "creator")


def _mention(uid, name):
    return f'<a href="tg://user?id={int(uid)}">{html.escape(name)}</a>'


async def _mute(chat, uid, minutes):
    await chat.restrict_member(uid, ChatPermissions.no_permissions(), until_date=datetime.now().astimezone() + timedelta(minutes=minutes))


async def _unmute(chat, uid):
    await chat.restrict_member(uid, (await chat.get_bot().get_chat(chat.id)).permissions or ChatPermissions.all_permissions())


async def group_cmd(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type == "private":
        return await msg.reply_text("Ye command group ke liye hai.")
    repo = get_ctx(context).repo
    key = f"g:{chat.id}"
    g = await data(repo, key)
    name, arg = _cmd(msg), _arg(msg)
    target = msg.reply_to_message.from_user if msg.reply_to_message else None
    if name == "rules":
        return await msg.reply_text(g.get("rules") or "Abhi rules set nahi hain.")
    if name == "filters":
        return await msg.reply_text(", ".join(g.get("filters", {})) or "Koi filter nahi.")
    if name == "top":
        top = g.get("top", {}) if g.get("day") == datetime.now(IST).date().isoformat() else {}
        rows = sorted(top.items(), key=lambda kv: -kv[1])[:10]
        names = g.get("seen", {})
        return await msg.reply_text("\n".join(f"{i}. {names.get(u, u)}: {n}" for i, (u, n) in enumerate(rows, 1)) or "Aaj koi count nahi.")
    if name == "report":
        if not msg.reply_to_message:
            return await msg.reply_text("Jis message ki report karni hai uspe reply karke /report bhejo.")
        admins = await chat.get_administrators()
        tags = " ".join(_mention(a.user.id, a.user.first_name) for a in admins if not a.user.is_bot)
        return await msg.reply_to_message.reply_text(f"Report: {tags}", parse_mode="HTML")
    if not await is_admin(chat, user.id):
        return await msg.reply_text("Ye sirf group admin kar sakta hai.")
    if name == "setrules":
        g["rules"] = arg[:2000]
    elif name in ("setwelcome", "setbye"):
        template = _template(msg)
        if not template or len(template) > 1500:
            return await msg.reply_text(f"Usage: /{name} <message>\n{{name}} aur {{group}} use kar sakte ho (max 1500 letters).")
        try:  # the preview also proves Telegram accepts the formatting
            await msg.reply_text(_fill(template, user.first_name, chat.title), parse_mode="HTML")
        except Exception:
            return await msg.reply_text("HTML tag mein galti hai, save nahi kiya. Har tag band karo, jaise <b>text</b>.")
        g["welcome_text" if name == "setwelcome" else "bye_text"] = template
        g["welcome" if name == "setwelcome" else "goodbye"] = True
    elif name in ("welcome", "goodbye", "antispam", "captcha"):
        if arg not in ("on", "off"):
            return await msg.reply_text(f"Usage: /{name} on|off")
        g[name] = arg == "on"
    elif name == "filter":
        word, _, reply = arg.partition(" ")
        if not reply or len(g.get("filters", {})) >= 30:
            return await msg.reply_text("Usage: /filter <word> <jawab> (max 30)")
        g.setdefault("filters", {})[word.lower()] = reply[:1000]
    elif name == "stopfilter":
        g.get("filters", {}).pop(arg.lower(), None)
    elif name == "tagall":
        people = list(g.get("seen", {}).items())[-30:]
        for i in range(0, len(people), 5):
            await msg.reply_text((html.escape(arg) + "\n" if i == 0 else "") + " ".join(_mention(u, n) for u, n in people[i:i + 5]), parse_mode="HTML")
        return
    else:  # warn, mute, unmute, kick, ban
        if target is None:
            return await msg.reply_text(f"Member ke message pe reply karke /{name} bhejo.")
        if target.is_bot or await is_admin(chat, target.id):
            return await msg.reply_text("Admin ya bot pe action nahi.")
        try:
            if name == "warn":
                warns = g.setdefault("warns", {})
                count = warns.get(str(target.id), 0) + 1
                warns[str(target.id)] = count % 3
                if count >= 3:
                    await _mute(chat, target.id, 60)
                    await msg.reply_text(f"{target.first_name}: 3 warnings, 1 ghante ke liye mute.")
                else:
                    await msg.reply_text(f"{target.first_name}: warning {count}/3")
            elif name == "mute":
                minutes = int(arg) if arg.isdigit() and 0 < int(arg) <= 10080 else 60
                await _mute(chat, target.id, minutes)
                await msg.reply_text(f"{minutes} minute ke liye mute.")
            elif name == "unmute":
                await _unmute(chat, target.id)
                await msg.reply_text("Unmute ho gaya.")
            else:
                await chat.ban_member(target.id)
                if name == "kick":
                    await chat.unban_member(target.id)
                await msg.reply_text(f"{target.first_name} {'kick' if name == 'kick' else 'ban'} ho gaya.")
        except Exception as exc:
            logger.warning("Moderation failed: %s", type(exc).__name__)
            await msg.reply_text("Nahi ho paaya. Bot ko ban/restrict permission do.")
        return await save(repo, key)
    await save(repo, key)
    await msg.reply_text("Ho gaya.")


async def watch(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not user or user.is_bot:
        return
    repo = get_ctx(context).repo
    u = await data(repo, f"u:{user.id}")
    if u.pop("afk", None) is not None:
        await save(repo, f"u:{user.id}")
        await msg.reply_text("Welcome back, AFK hata diya.")
    if chat.type == "private":
        return
    from novamind.handlers.menu import clean_group

    await clean_group(context.bot, chat.id)
    if msg.reply_to_message and msg.reply_to_message.from_user:
        other = msg.reply_to_message.from_user
        away = (await data(repo, f"u:{other.id}")).get("afk")
        if away is not None:
            await msg.reply_text(f"{other.first_name} AFK hai. {away}")
    key = f"g:{chat.id}"
    g = await data(repo, key)
    today = datetime.now(IST).date().isoformat()
    if g.get("day") != today:
        g["day"], g["top"] = today, {}
    uid = str(user.id)
    g.setdefault("seen", {})[uid] = user.first_name
    g["top"][uid] = g["top"].get(uid, 0) + 1
    text = (msg.text or msg.caption or "").lower()
    if g.get("antispam"):
        recent = [t for t in _flood.get((chat.id, user.id), []) if time.monotonic() - t < 8] + [time.monotonic()]
        _flood[(chat.id, user.id)] = recent
        link = any(e.type in ("url", "text_link") for e in (*msg.entities, *msg.caption_entities))
        if (link or len(recent) >= 6) and not await is_admin(chat, user.id):
            try:
                if link:
                    await msg.delete()
                else:
                    await _mute(chat, user.id, 5)
                    _flood.pop((chat.id, user.id))
            except Exception as exc:
                logger.warning("Antispam failed: %s", type(exc).__name__)
            return
    for word, reply in g.get("filters", {}).items():
        if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text):
            await msg.reply_text(reply)
            break
    if time.monotonic() - _saved.get(key, 0) > 60:  # limit database writes
        await save(repo, key)


async def joined(update, context):
    msg, chat = update.effective_message, update.effective_chat
    g = await data(get_ctx(context).repo, f"g:{chat.id}")
    for m in msg.new_chat_members:
        if m.is_bot:
            continue
        if g.get("captcha"):
            try:
                await chat.restrict_member(m.id, ChatPermissions.no_permissions())
                sent = await msg.reply_text(f"{m.first_name}, 2 minute mein button dabao.", reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("Main insaan hoon", callback_data=f"cap:{m.id}")]]))
                _captcha[(chat.id, m.id)] = (time.monotonic() + 120, sent.message_id)
            except Exception as exc:
                logger.warning("Captcha failed: %s", type(exc).__name__)
        if g.get("welcome"):
            if g.get("welcome_text"):
                await msg.reply_text(_fill(g["welcome_text"], m.first_name, chat.title), parse_mode="HTML")
            else:
                await msg.reply_text(f"Welcome {m.first_name}! 👋\n{g.get('rules', '')}")


def _template(msg):
    """Typed HTML tags are used as written; otherwise Telegram's own bold/italic formatting is kept."""
    typed = re.search(r"</?(b|strong|i|em|u|s|code|pre|a|blockquote|tg-spoiler)\b", msg.text)
    parts = (msg.text if typed else msg.text_html).split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _fill(template, name, group):
    return template.replace("{name}", html.escape(name)).replace("{group}", html.escape(group or ""))


async def left(update, context):
    msg, chat = update.effective_message, update.effective_chat
    member = msg.left_chat_member
    if not member or member.is_bot:
        return
    g = await data(get_ctx(context).repo, f"g:{chat.id}")
    if g.get("goodbye"):
        default = "{name} group chhod ke chale gaye. Bye! 👋"
        await msg.reply_text(_fill(g.get("bye_text") or default, member.first_name, chat.title), parse_mode="HTML")


async def captcha_ok(update, context):
    q = update.callback_query
    uid = int(q.data.split(":")[1])
    if q.from_user.id != uid:
        return await q.answer("Ye aapke liye nahi hai.")
    chat = update.effective_chat
    await _unmute(chat, uid)
    _captcha.pop((chat.id, uid), None)
    await q.answer("Verified")
    await q.message.delete()


async def personal(update, context):
    msg, user = update.effective_message, update.effective_user
    repo = get_ctx(context).repo
    key = f"u:{user.id}"
    u = await data(repo, key)
    name, arg = _cmd(msg), _arg(msg)
    if name in ("remember", "forget", "mydata", "mode", "lang") and update.effective_chat.type != "private":
        return await msg.reply_text("Ye private chat mein use karo.")
    if name == "mydata":
        return await msg.reply_text(f"Mode: {u.get('mode', 'normal')}\nLanguage: {u.get('lang', 'auto')}\nYaad: " + ("; ".join(u.get("notes", [])) or "kuch nahi"))
    if name == "mode":
        if arg not in (*MODES, "normal"):
            return await msg.reply_text("Usage: /mode chill|savage|topper|normal")
        u["mode"] = arg
    elif name == "lang":
        if arg not in (*LANGS, "auto"):
            return await msg.reply_text("Usage: /lang hindi|odia|english|auto")
        u["lang"] = arg
    elif name == "remember":
        if not arg:
            return await msg.reply_text("Usage: /remember mera exam 5 tareekh ko hai")
        u["notes"] = (u.get("notes", []) + [arg[:200]])[-10:]
    elif name == "forget":
        u.pop("notes", None)
    elif name == "afk":
        u["afk"] = arg[:100]
    await save(repo, key)
    await msg.reply_text("Ho gaya.")


async def remind(update, context):
    msg = update.effective_message
    when, _, text = _arg(msg).partition(" ")
    now = datetime.now().astimezone()
    rel = re.fullmatch(r"(\d{1,4})([mh])", when)
    at = None
    if rel:
        at = now + timedelta(minutes=int(rel[1]) * (60 if rel[2] == "h" else 1))
    elif re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", when):
        ist = datetime.now(IST)
        hour, minute = map(int, when.split(":"))
        at = ist.replace(hour=hour, minute=minute, second=0)
        if at <= ist:
            at += timedelta(days=1)
    if at is None or not text:
        return await msg.reply_text("Usage: /remind 30m paani peena  ya  /remind 17:00 class")
    repo = get_ctx(context).repo
    async with _lock:
        r = await data(repo, "reminders")
        jobs = r.setdefault("jobs", [])
        if sum(j["user"] == update.effective_user.id for j in jobs) >= 5:
            return await msg.reply_text("Max 5 reminders.")
        jobs.append({"chat": update.effective_chat.id, "user": update.effective_user.id, "at": at.timestamp(), "text": text[:500]})
        await save(repo, "reminders")
    await msg.reply_text("Reminder set.")


async def tick(ctx, bot):
    async with _lock:
        r = await data(ctx.repo, "reminders")
        due = [j for j in r.get("jobs", []) if j["at"] <= time.time()]
        if due:
            r["jobs"] = [j for j in r["jobs"] if j not in due]
            await save(ctx.repo, "reminders")
    for j in due:
        try:
            await bot.send_message(j["chat"], f"⏰ Reminder: {j['text']}")
        except Exception as exc:
            logger.warning("Reminder failed: %s", type(exc).__name__)
    for (chat_id, uid), (deadline, message_id) in list(_captcha.items()):
        if time.monotonic() > deadline:
            _captcha.pop((chat_id, uid))
            try:
                await bot.ban_chat_member(chat_id, uid)
                await bot.unban_chat_member(chat_id, uid)
                await bot.delete_message(chat_id, message_id)
            except Exception as exc:
                logger.warning("Captcha kick failed: %s", type(exc).__name__)


async def sticker(update, context):
    msg = update.effective_message
    source = msg.reply_to_message
    if not source or not source.photo or (source.photo[-1].file_size or 0) > 5_000_000:
        return await msg.reply_text("Kisi photo pe reply karke /sticker bhejo.")
    from PIL import Image

    raw = bytes(await (await source.photo[-1].get_file()).download_as_bytearray())
    image = Image.open(io.BytesIO(raw)).convert("RGBA")
    scale = 512 / max(image.size)
    image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
    out = io.BytesIO()
    image.save(out, "WEBP")
    out.seek(0)
    await msg.reply_sticker(out)


async def broadcast(update, context):
    msg, ctx = update.effective_message, get_ctx(context)
    if update.effective_user.id != ctx.config.admin_id or update.effective_chat.type != "private":
        return
    arg = _arg(msg)
    if arg != "confirm":
        context.user_data["broadcast"] = arg[:3000]
        return await msg.reply_text(f"Preview:\n\n{arg}\n\nBhejne ke liye /broadcast confirm" if arg else "Usage: /broadcast <message>")
    text = context.user_data.pop("broadcast", "")
    if not text:
        return await msg.reply_text("Pehle /broadcast <message> bhejo.")
    sent = 0
    for row in await ctx.repo._db.fetchall("SELECT user_id FROM users"):
        try:
            await context.bot.send_message(row["user_id"], text)
            sent += 1
        except Exception:
            pass  # blocked the bot
        await asyncio.sleep(0.1)
    await msg.reply_text(f"{sent} users ko bheja.")


GROUP_COMMANDS = ["rules", "setrules", "welcome", "warn", "mute", "unmute", "kick", "ban", "filter", "filters",
                  "stopfilter", "antispam", "captcha", "report", "top", "tagall", "setwelcome", "setbye", "goodbye"]
PERSONAL_COMMANDS = ["mode", "lang", "remember", "forget", "mydata", "afk"]


def register_group_handlers(application):
    application.add_handler(CommandHandler(GROUP_COMMANDS, group_cmd))
    application.add_handler(CommandHandler(PERSONAL_COMMANDS, personal))
    for name, fn in (("remind", remind), ("sticker", sticker), ("broadcast", broadcast)):
        application.add_handler(CommandHandler(name, fn))
    application.add_handler(CallbackQueryHandler(captcha_ok, pattern=r"^cap:\d+$"))
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, joined))
    application.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, left))
    application.add_handler(MessageHandler(~filters.COMMAND & ~filters.StatusUpdate.ALL, watch), group=2)


from novamind.handlers.extras import IST  # noqa: E402  (India time, shared with /schedule)
