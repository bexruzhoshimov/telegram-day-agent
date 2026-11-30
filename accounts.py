"""Ko'p userli qism: userlar (admin tasdiqlaydi), shifrlangan sirlar (Telegram sessiya, AI kalitlar), ro'yxatdan o'tish,
sozlamalar menyusi. Umumiy baza bot.db; har userning o'z bazasi users/<id>/data.db (agent.db)."""
import json
import logging
import os
import shutil
import sqlite3
from contextlib import contextmanager

from cryptography.fernet import Fernet
from telegram import (InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, KeyboardButton, ReplyKeyboardMarkup,
                      ReplyKeyboardRemove, Update)
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, TypeHandler

import agent

log = logging.getLogger("day-agent.accounts")
GDB = agent.BASE / "bot.db"
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x]
API_ID, API_HASH = int(os.environ.get("TG_API_ID") or 0), os.environ.get("TG_API_HASH", "")
AI_NAMES = {"gemini": "Gemini", "openai": "OpenAI (GPT)", "claude": "Claude", "groq": "Groq"}
KEY_URLS = {"gemini": "aistudio.google.com/apikey", "openai": "platform.openai.com/api-keys",
            "claude": "platform.claude.com/settings/keys", "groq": "console.groq.com/keys"}
NOTIFY = {  # sozlamadagi bildirishnomalar: kalit -> nomi (agent.on(kalit) bilan tekshiriladi)
    "brief": "🌅 Ertalabki brifing, dars eslatmasi",
    "plan": "🌙 Kechki sarhisob va reja",
    "checkin": "📍 «Hozir nima qilyapsiz?»",
    "learn": "🎓 Til mashqi",
    "ask": "🧠 Men haqimda savollar (online paytda, kuniga 3 tagacha)",
    "youtube": "▶️ YouTube dayjest",
    "google": "📧 Gmail / Google Tasks",
    "humo": "💳 HUMO amaliyotlari",
    "unanswered": "💬 Javobsiz xabarlar",
    "assign": "📌 Menga berilgan topshiriqlar",
    "homework": "📚 Guruhlardan uy vazifa",
    "dashboard": "📊 Haftalik Telegram dashboard",
    "style": "🗣 Javoblar mening yozish uslubimda",
}
MENU_BTN = "⚙️ Sozlamalar"
DEFAULT_AI_LIMIT = 30
HELP = ("Matn yoki ovozli xabar yuboring:\n"
        "• \"Ertaga 15:00 da Sardorga qo'ng'iroq qilishni eslat\"\n"
        "• \"Juma kunigacha hisobotni topshirishim kerak\"\n"
        "• \"Ertaga nechchida bo'shayman?\"\n"
        "• \"Hozir kutubxonadaman, uy vazifa qilyapman\"\n\n"
        "/today — bugun, /plan — ertangi reja, /list — ochiq ro'yxat, /day — kundalik, /money — pul hisoboti, "
        "/learn — til mashqi, /stats — statistika, /dashboard — Telegram faolligingiz, /settings — sozlamalar")
CONSENT = ("👋 Salom! Men kun rejalashtiruvchi yordamchiman: dars jadvali, vazifalar, eslatmalar, pul hisobi.\n\n"
           "Telegram akkauntingizga ulanib quyidagilarni qilaman:\n"
           "• HUMO xabarlaridan xarajatlarni hisoblayman\n"
           "• guruhlardagi uy vazifalar va sizga berilgan topshiriqlarni topaman\n"
           "• shaxsiy chatlarda o'zingiz yozgan xabarlardan yozish uslubingizni o'rganaman — bu xabarlar serverda "
           "saqlanadi va tahlil uchun AI'ga (Gemini va b.) yuboriladi\n"
           "• qaysi soatlarda faolligingiz va kim bilan ko'p yozishishingiz bo'yicha grafiklar chiqaraman\n\n"
           "Hammasini istalgan payt ⚙️ Sozlamalar → 🗑 orqali butunlay o'chirasiz.\n\n"
           "Rozi bo'lsangiz, pastdagi tugma bilan raqamingizni ulashing 👇")
_fernet = None


def fernet() -> Fernet:
    global _fernet
    if not _fernet:
        key = os.environ.get("SECRET_KEY")
        if not key:  # birinchi ishga tushish: kalit .env ga yoziladi. Yo'qolsa saqlangan sirlar o'qilmaydi!
            key = Fernet.generate_key().decode()
            with open(agent.BASE / ".env", "a", encoding="utf-8") as f:
                f.write(f"\nSECRET_KEY={key}\n")
            os.environ["SECRET_KEY"] = key
        _fernet = Fernet(key.encode())
    return _fernet


@contextmanager
def gdb():
    conn = sqlite3.connect(GDB, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    with gdb() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT, username TEXT, phone TEXT, status TEXT,
                created_at TEXT, approved_at TEXT);
            CREATE TABLE IF NOT EXISTS secrets (id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, kind TEXT,
                value TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS ai_usage (uid INTEGER, day TEXT, src TEXT, n INTEGER, PRIMARY KEY (uid, day, src));
            CREATE TABLE IF NOT EXISTS errors (id INTEGER PRIMARY KEY AUTOINCREMENT, sig TEXT UNIQUE, at TEXT, last_at TEXT,
                sent_at TEXT, uid INTEGER, place TEXT, text TEXT, tb TEXT, n INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        """)


def now() -> str:
    return agent.now_local().isoformat(timespec="minutes")


# ---------- userlar ----------
def user(uid: int):
    with gdb() as c:
        return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def active_ids() -> list[int]:
    with gdb() as c:
        return [r["id"] for r in c.execute("SELECT id FROM users WHERE status='active'")]


def name(uid: int | None = None) -> str:
    row = user(uid or agent.UID.get())
    return (row["name"] if row else "") or "foydalanuvchi"


def is_admin(uid: int | None = None) -> bool:
    return (uid or agent.UID.get(None)) in ADMIN_IDS


def set_status(uid: int, status: str):
    with gdb() as c:
        c.execute("UPDATE users SET status=?, approved_at=COALESCE(approved_at, CASE WHEN ?='active' THEN ? END) WHERE id=?",
                  (status, status, now(), uid))


def setting(key: str, default: str = "") -> str:
    with gdb() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value):
    with gdb() as c:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))


def ai_limit() -> int:
    return int(setting("ai_limit", str(DEFAULT_AI_LIMIT)))


def count_ai(uid: int, src: str):
    """src: 'own' (userning o'z kaliti) yoki 'admin' (admin kaliti, limit shundan hisoblanadi)."""
    with gdb() as c:
        c.execute("INSERT INTO ai_usage (uid, day, src, n) VALUES (?, ?, ?, 1) ON CONFLICT(uid, day, src) DO UPDATE SET n=n+1",
                  (uid, agent.now_local().date().isoformat(), src))


def used_ai(uid: int, src: str = "admin") -> int:
    with gdb() as c:
        row = c.execute("SELECT n FROM ai_usage WHERE uid=? AND day=? AND src=?",
                        (uid, agent.now_local().date().isoformat(), src)).fetchone()
    return row["n"] if row else 0


# ---------- sirlar (shifrlangan) ----------
def add_secret(uid: int, kind: str, value: str) -> int:
    with gdb() as c:
        return c.execute("INSERT INTO secrets (uid, kind, value, created_at) VALUES (?, ?, ?, ?)",
                         (uid, kind, fernet().encrypt(value.encode()).decode(), now())).lastrowid


def secrets(uid: int, kind: str) -> list[tuple[int, str]]:
    with gdb() as c:
        rows = c.execute("SELECT id, value FROM secrets WHERE uid=? AND kind=? ORDER BY id", (uid, kind)).fetchall()
    return [(r["id"], fernet().decrypt(r["value"].encode()).decode()) for r in rows]


def del_secret(uid: int, sid: int):
    with gdb() as c:
        c.execute("DELETE FROM secrets WHERE uid=? AND id=?", (uid, sid))


def get_session(uid: int) -> str | None:
    s = secrets(uid, "tg")
    return s[0][1] if s else None


def save_session(uid: int, session: str):
    with gdb() as c:
        c.execute("DELETE FROM secrets WHERE uid=? AND kind='tg'", (uid,))
    add_secret(uid, "tg", session)


def drop_session(uid: int):
    with gdb() as c:
        c.execute("DELETE FROM secrets WHERE uid=? AND kind='tg'", (uid,))


async def wipe(uid: int):
    """Userning hamma narsasini o'chiradi: Telegram sessiyani yopadi (log_out), sirlar, statistika, papka, user yozuvi."""
    await tglogin.drop(uid)
    await tg_user.logout(uid)
    with gdb() as c:
        for table in ("secrets", "ai_usage"):
            c.execute(f"DELETE FROM {table} WHERE uid=?", (uid,))
        c.execute("DELETE FROM users WHERE id=?", (uid,))
    shutil.rmtree(agent.BASE / "users" / str(uid), ignore_errors=True)
    agent.forget(uid)


# ---------- kirish nazorati ----------
def contact_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[KeyboardButton("📱 Raqamni ulashish", request_contact=True)]], resize_keyboard=True,
                               one_time_keyboard=True)


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Har update'dan oldin (group -1): userni aniqlaydi, UID'ni o'rnatadi. Yangi user: kontakt → admin tasdig'i.
    Tasdiqlanmaganlar shu yerda to'xtaydi."""
    u, chat = update.effective_user, update.effective_chat
    if not u or not chat or chat.type != "private" or u.is_bot:
        raise ApplicationHandlerStop  # bot faqat shaxsiy chatda ishlaydi
    with gdb() as c:
        row = c.execute("SELECT status, phone FROM users WHERE id=?", (u.id,)).fetchone()
        if row:
            c.execute("UPDATE users SET name=?, username=? WHERE id=?", (u.first_name, u.username, u.id))
        else:
            c.execute("INSERT INTO users (id, name, username, status, created_at, approved_at) VALUES (?,?,?,?,?,?)",
                      (u.id, u.first_name, u.username, "active" if u.id in ADMIN_IDS else "pending", now(),
                       now() if u.id in ADMIN_IDS else None))
    status, phone = (row["status"], row["phone"]) if row else ("active" if u.id in ADMIN_IDS else "pending", None)
    agent.set_user(u.id)
    msg = update.message
    if msg and msg.contact:
        if msg.contact.user_id != u.id:
            await msg.reply_text("⚠ Pastdagi tugma orqali o'zingizning raqamingizni ulashing.", reply_markup=contact_kb())
            raise ApplicationHandlerStop
        with gdb() as c:
            c.execute("UPDATE users SET phone=? WHERE id=?", (msg.contact.phone_number, u.id))
        if status == "active":  # Telegram'ga ulanish (yoki boshqa raqam bilan qayta ulanish)
            await msg.reply_text("✅ Raqam qabul qilindi.", reply_markup=main_kb())
            await tglogin.begin(context.bot, u.id, msg.contact.phone_number)
        elif status == "pending":
            await admin.notify_new(context.bot, u, msg.contact.phone_number)
            await msg.reply_text("⏳ Rahmat! So'rovingiz adminga yuborildi. Tasdiqlangach shu yerga xabar keladi.",
                                 reply_markup=ReplyKeyboardRemove())
        raise ApplicationHandlerStop
    if status == "active":
        return
    if update.callback_query:
        await update.callback_query.answer()
    elif msg and status == "pending":
        if phone:
            await msg.reply_text("⏳ So'rovingiz adminda. Tasdiqlangach shu yerga xabar keladi.")
        else:
            await msg.reply_text(CONSENT, reply_markup=contact_kb())
    raise ApplicationHandlerStop


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([[MENU_BTN, insight.DASH_BTN]], resize_keyboard=True)


async def ask_login(bot, uid: int):
    """Telegram akkaunt ulanmagan userga: raqam bo'lsa — kod yuborish tugmasi, bo'lmasa — kontakt so'rash."""
    row = user(uid)
    if row and row["phone"]:
        await bot.send_message(uid, "📱 Endi Telegram akkauntingizni ulaymiz. Tugmani bosing — Telegram'dan kod keladi, "
                                    "uni shu yerda tugmalar bilan kiritasiz.",
                               reply_markup=Kb([[Btn("📲 Kodni yuborish", callback_data="tgl:start")],
                                                [Btn("⏭ Keyinroq", callback_data="set:tgskip")]]))
    else:
        await bot.send_message(uid, CONSENT, reply_markup=contact_kb())


async def welcome(bot, uid: int):
    """Tasdiqlangan userga birinchi xabar. Alohida task'da chaqirilsa ham bo'ladi (o'zi UID o'rnatadi)."""
    agent.set_user(uid)
    agent.set_meta("welcomed", "1")
    await bot.send_message(uid, f"Men kun rejalashtiruvchi yordamchingizman.\n\n{HELP}", reply_markup=main_kb())
    if not get_session(uid):
        await ask_login(bot, uid)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not agent.get_meta("welcomed"):
        return await welcome(context.bot, uid)
    await update.message.reply_text(HELP, reply_markup=main_kb())
    if not get_session(uid):
        await ask_login(context.bot, uid)


# ---------- sozlamalar ----------
def masked(key: str) -> str:
    return f"…{key[-4:]}"


def settings_view(uid: int) -> tuple[str, Kb]:
    keys = " · ".join(f"{AI_NAMES[p].split()[0]} {len(secrets(uid, p))}" for p in AI_NAMES)
    off = agent.off()
    text = (f"⚙️ Sozlamalar\n\n📱 Telegram: {'✅ ulangan' if get_session(uid) else '❌ ulanmagan'}\n"
            f"🔑 AI kalitlar: {keys}\n🎓 Dars guruhlari: {', '.join(agent.groups()) or 'tanlanmagan'}\n"
            f"🔔 Bildirishnomalar: {len(NOTIFY) - len(off)}/{len(NOTIFY)} yoqilgan")
    return text, Kb([[Btn("📱 Telegram", callback_data="set:tg"), Btn("🔑 AI kalitlar", callback_data="set:ai")],
                     [Btn("🎓 Guruhlar", callback_data="set:groups"), Btn("🔔 Bildirishnomalar", callback_data="set:notify")],
                     [Btn("🗑 Ma'lumotlarimni o'chirish", callback_data="set:wipe")]])


def ai_view(uid: int) -> tuple[str, Kb]:
    lines, rows = [], []
    for p, title in AI_NAMES.items():
        keys = secrets(uid, p)
        lines.append(f"• {title}: " + (", ".join(masked(k) for _, k in keys) if keys else "yo'q"))
        rows.append([Btn(f"➕ {title}", callback_data=f"set:add:{p}")] +
                    [Btn(f"🗑 {masked(k)}", callback_data=f"set:kdel:{sid}") for sid, k in keys[:3]])
    note = "" if is_admin(uid) else (f"\n\nKalitingiz bo'lmasa yoki limiti tugasa, admin kaliti bilan kuniga {ai_limit()} ta "
                                     f"so'rov (bugun {used_ai(uid)} ta ishlatildi).")
    rows.append([Btn("⬅️ Orqaga", callback_data="set:home")])
    return ("🔑 AI kalitlar\n\n" + "\n".join(lines) + "\n\nBir nechta kalit qo'shsangiz, biri limitga yetganda keyingisi "
            "ishlaydi. Tartib: Gemini → GPT → Claude → Groq." + note, Kb(rows))


def notify_view() -> tuple[str, Kb]:
    off = agent.off()
    rows = [[Btn(f"{'❌' if k in off else '✅'} {label}", callback_data=f"set:tog:{k}")] for k, label in NOTIFY.items()]
    rows.append([Btn("⬅️ Orqaga", callback_data="set:home")])
    return "🔔 Bildirishnomalar\n\nBosib yoqing yoki o'chiring:", Kb(rows)


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("await", None)
    text, kb = settings_view(update.effective_user.id)
    await update.effective_message.reply_text(text, reply_markup=kb)


async def on_set(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q, uid = update.callback_query, update.effective_user.id
    await q.answer()
    _, action, *rest = q.data.split(":")
    back = Kb([[Btn("⬅️ Orqaga", callback_data="set:home")]])
    if action == "home":
        context.user_data.pop("await", None)
        await q.edit_message_text(*settings_view(uid)[:1], reply_markup=settings_view(uid)[1])
    elif action == "tg":
        if get_session(uid):
            await q.edit_message_text("📱 Telegram akkaunt ulangan.\n\nChiqsangiz sessiya Telegram'da ham yopiladi.",
                                      reply_markup=Kb([[Btn("🚪 Chiqish", callback_data="set:tgout")],
                                                       [Btn("⬅️ Orqaga", callback_data="set:home")]]))
        else:
            await q.edit_message_text("📱 Telegram akkaunt ulanmagan.", reply_markup=Kb([
                [Btn("📱 Ulash", callback_data="tgl:start")], [Btn("⬅️ Orqaga", callback_data="set:home")]]))
    elif action == "tgout":
        await tg_user.logout(uid)
        await q.edit_message_text("🚪 Telegram akkauntdan chiqildi, sessiya o'chirildi.", reply_markup=back)
    elif action == "tgskip":
        await q.edit_message_text("👌 Keyinroq: ⚙️ Sozlamalar → 📱 Telegram orqali ulashingiz mumkin.")
    elif action == "ai":
        await q.edit_message_text(*ai_view(uid)[:1], reply_markup=ai_view(uid)[1])
    elif action == "add":
        context.user_data["await"] = f"key:{rest[0]}"
        await q.edit_message_text(f"🔑 {AI_NAMES[rest[0]]} kalitini yuboring — xabaringiz darhol o'chiriladi.\n"
                                  f"Kalit olish: {KEY_URLS[rest[0]]}", reply_markup=back)
    elif action == "kdel":
        del_secret(uid, int(rest[0]))
        await q.edit_message_text(*ai_view(uid)[:1], reply_markup=ai_view(uid)[1])
    elif action == "groups":
        context.user_data["await"] = "groups"
        await q.edit_message_text("🎓 Guruh nomlarini vergul bilan yuboring (ilmvaqti.uz dagi kabi), masalan:\n"
                                  "24-101 (UZ), ENG Intermediate 3", reply_markup=back)
    elif action == "notify":
        await q.edit_message_text(*notify_view()[:1], reply_markup=notify_view()[1])
    elif action == "tog":
        off = set(agent.off()) ^ {rest[0]}
        agent.set_meta("off", json.dumps(sorted(off)))
        await q.edit_message_text(*notify_view()[:1], reply_markup=notify_view()[1])
    elif action == "wipe":
        await q.edit_message_text("🗑 Hamma ma'lumotingiz (vazifalar, kundalik, moliya, kalitlar, Telegram sessiya) butunlay "
                                  "o'chiriladi. Qaytarib bo'lmaydi. Ishonchingiz komilmi?",
                                  reply_markup=Kb([[Btn("✅ Ha, hammasini o'chir", callback_data="set:wipe2")],
                                                   [Btn("⬅️ Yo'q", callback_data="set:home")]]))
    elif action == "wipe2":
        await wipe(uid)
        await q.edit_message_text("🗑 Hammasi o'chirildi. Qaytadan foydalanish uchun /start bosing (admin yana tasdiqlaydi).")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Sozlamadagi kutilayotgan matn (kalit, guruhlar) yoki menyu tugmasi. Ishlatilgan bo'lsa True."""
    msg, uid = update.effective_message, update.effective_user.id
    text = (msg.text or "").strip()
    if text == MENU_BTN:
        await settings_cmd(update, context)
        return True
    waiting = context.user_data.get("await") or ""
    if waiting.startswith("key:"):
        context.user_data.pop("await")
        provider = waiting[4:]
        try:
            await msg.delete()  # kalit chatda ochiq qolmasin
        except Exception:
            pass
        err = await gemini.check_key(provider, text)
        if err:
            await msg.chat.send_message(f"❌ Kalit ishlamadi: {err}")
        else:
            add_secret(uid, provider, text)
            await msg.chat.send_message(f"✅ {AI_NAMES[provider]} kaliti qo'shildi ({masked(text)}).")
        await msg.chat.send_message(*ai_view(uid)[:1], reply_markup=ai_view(uid)[1])
        return True
    if waiting == "groups":
        context.user_data.pop("await")
        groups = [g.strip() for g in text.split(",") if g.strip()]
        agent.set_meta("groups", json.dumps(groups, ensure_ascii=False))
        found = await agent.fetch_timetable()
        await msg.reply_text(f"🎓 Saqlandi: {', '.join(groups)}\nJadvalda {len(found)} ta dars topildi."
                             + ("" if found else "\n⚠ Nomlar ilmvaqti.uz dagi bilan aynan bir xil bo'lishi kerak."))
        return True
    return False


def migrate():
    """Bir martalik: eski bitta userli fayllar (data.db, user.session, google_token.json, .env kalitlari) admin'ga o'tadi."""
    old = agent.BASE / "data.db"
    if not old.exists():
        return
    conn = sqlite3.connect(old)
    row = conn.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('welcomed', '1')")  # guruhlar: ⚙️ Sozlamalar'da
    conn.commit()
    conn.close()
    uid = int(row[0]) if row else ADMIN_IDS[0]
    d = agent.BASE / "users" / str(uid)
    d.mkdir(parents=True, exist_ok=True)
    for f in ("data.db", "timetable.json", "google_token.json"):
        if (agent.BASE / f).exists():
            shutil.move(agent.BASE / f, d / f)
    with gdb() as c:
        c.execute("INSERT OR IGNORE INTO users (id, name, status, created_at, approved_at) VALUES (?, 'Admin', 'active', ?, ?)",
                  (uid, now(), now()))
    if (agent.BASE / "user.session").exists():
        from telethon.sessions import SQLiteSession, StringSession
        s = SQLiteSession(str(agent.BASE / "user"))
        save_session(uid, StringSession.save(s))
        s.close()
        (agent.BASE / "user.session").rename(d / "user.session.bak")  # tekshirilgach o'chiriladi
    for kind, env in (("gemini", "GEMINI_API_KEY"), ("openai", "OPENAI_API_KEY"), ("groq", "GROQ_API_KEY")):
        for key in os.environ.get(env, "").split(","):
            if key.strip():
                add_secret(uid, kind, key.strip())
    if uid not in ADMIN_IDS:
        ADMIN_IDS.append(uid)
        with open(agent.BASE / ".env", "a", encoding="utf-8") as f:
            f.write(f"\nADMIN_IDS={','.join(map(str, ADMIN_IDS))}\n")
    log.info("Eski ma'lumotlar admin %s ga ko'chirildi", uid)


def register(app):
    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(CallbackQueryHandler(on_set, pattern=r"^set:"))


import admin  # noqa: E402  (bular ham accounts'ni import qiladi)
import gemini  # noqa: E402
import insight  # noqa: E402
import tg_user  # noqa: E402
import tglogin  # noqa: E402
