"""O'zini o'qitish: user Telegram'da online bo'lganda kuniga 3 tagacha savol (oralig'i 3 soat) -> javob fact jadvaliga.
Telegram ulanmagan bo'lsa kuniga 1 ta. Navbat: 1) ko'p rad etilgan odam ("tekshirmay qo'yaymi?"), 2) ko'p yozishadigan,
lekin kimligi noma'lum odam / o'zi haqida savol (almashib turadi)."""
import json
import logging
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes
from telethon.utils import get_display_name

import agent
import gemini
import life
import insight
import tg_user

log = logging.getLogger("day-agent.ask")
ROLES = ["Rahbar", "Hamkasb", "Mijoz", "O'qituvchi", "Kursdosh", "Do'st", "Oila", "Boshqa"]
CHECKIN_GAP_MIN = 45   # "📍 Hozir nima qilyapsiz?" dan keyin shuncha daqiqa o'tmasa so'ramaydi
ASK_PER_DAY, ASK_GAP_H = 3, 3
SELF_SCHEMA = {"type": "OBJECT", "properties": {"question": {"type": "STRING"}}, "required": ["question"]}


def init():
    with agent.db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS ask_log (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, "
                     "name TEXT, at TEXT)")


def log_ask(key: str, name: str) -> int:
    with agent.db() as conn:
        return conn.execute("INSERT INTO ask_log (key, name, at) VALUES (?, ?, ?)",
                            (key, name, agent.now_local().isoformat(timespec="minutes"))).lastrowid


def muted() -> list:
    return json.loads(agent.get_meta("assign_mute") or "[]")


def pending(question: str):
    """Ochiq savol: keyingi erkin javob shu savolga bo'lishi mumkin (agent konteksti uchun)."""
    agent.set_meta("ask_pending", json.dumps({"q": question, "at": agent.now_local().isoformat(timespec="minutes")}))


def context_text() -> str:
    p = json.loads(agent.get_meta("ask_pending") or "{}")
    if not p or agent.now_local().replace(tzinfo=None) - datetime.fromisoformat(p["at"]).replace(tzinfo=None) > timedelta(hours=12):
        return ""
    return (f"\n\nThe bot asked them at {p['at'][11:]} to learn about them: \"{p['q']}\". If their message answers it, "
            "add a remember action with the answer as a fact.")


async def mute_question():
    with agent.db() as conn:
        rows = conn.execute("SELECT who, COUNT(*) n FROM assign_ex GROUP BY who HAVING SUM(ok)=0 AND COUNT(*)>=3").fetchall()
        done = {r["key"] for r in conn.execute("SELECT key FROM ask_log WHERE key LIKE 'mute:%'")}
    for r in rows:
        if r["who"] not in muted() and f"mute:{r['who']}" not in done:
            i = log_ask(f"mute:{r['who']}", r["who"])
            return (f"🧠 {r['who']}'ning {r['n']} ta taklifini rad etdingiz. Uning xabarlarini umuman tekshirmay qo'yaymi?",
                    [[InlineKeyboardButton("Ha", callback_data=f"ask:{i}:1"),
                      InlineKeyboardButton("Yo'q, tekshiraver", callback_data=f"ask:{i}:0")]])


async def person_question():
    if not tg_user.cl():
        return None
    facts = life.context_text().lower()
    with agent.db() as conn:
        done = {r["key"] for r in conn.execute("SELECT key FROM ask_log WHERE key LIKE 'person:%'")}
    people = insight.top_peers(20)  # avval eng ko'p yozishadiganlar, keyin yaqinda yozishganlar
    async for d in tg_user.cl().iter_dialogs(limit=40):
        if insight.person(d.entity):
            people.append((d.entity.id, get_display_name(d.entity)))
    for pid, name in people:
        if not name or f"person:{pid}" in done or name.lower() in facts:
            continue
        i = log_ask(f"person:{pid}", name)
        btns = [InlineKeyboardButton(r, callback_data=f"ask:{i}:{n}") for n, r in enumerate(ROLES)]
        btns.append(InlineKeyboardButton("⏭", callback_data=f"ask:{i}:skip"))
        return f"🧠 {name} sizga kim?", [btns[k:k + 3] for k in range(0, 9, 3)]


async def self_question():
    with agent.db() as conn:
        asked = [r["name"] for r in conn.execute("SELECT name FROM ask_log WHERE key LIKE 'self:%' ORDER BY id DESC LIMIT 10")]
    prompt = f"""You are the user's personal assistant bot. You want to know them better, to plan their days and to spot tasks
other people give them. Known facts about them:
{life.context_text()}

People they text most: {', '.join(n for _, n in insight.top_peers(8)) or '(unknown)'}

Questions you already asked (do not repeat them):
{chr(10).join('- ' + q for q in asked) or '(none)'}

Ask ONE short, friendly question in Uzbek (Latin script) about something useful you still do not know: their work,
study, goals, daily routine, important people, preferences or health. Ask about their life, never about the bot's
own settings or features. One sentence, no greeting."""
    q = json.loads(await gemini.gemini([{"text": prompt}], SELF_SCHEMA))["question"].strip()
    if not q:
        return None
    log_ask(f"self:{agent.now_local():%Y-%m-%dT%H:%M}", q)
    pending(q)
    return f"🧠 {q}\n\n(Yozib yoki ovozli javob bering, eslab qolaman)", None


async def tick(context, now: datetime, owner_id: int, in_lesson: bool):
    today = now.date().isoformat()
    day, n = (agent.get_meta("ask_n") or ":0").rsplit(":", 1)
    n = int(n) if day == today else 0
    online = tg_user.ONLINE.get(owner_id)  # None: Telegram ulanmagan
    if n >= ASK_PER_DAY or not 9 <= now.hour < 22 or in_lesson or online is False or (online is None and n >= 1):
        return
    last = agent.get_meta("ask_at")
    if last and now - datetime.fromisoformat(last) < timedelta(hours=ASK_GAP_H):
        return
    checkin = agent.get_meta("checkin_at")
    if checkin and (now.replace(tzinfo=None) - datetime.fromisoformat(checkin)).total_seconds() < CHECKIN_GAP_MIN * 60:
        return
    agent.set_meta("ask_n", f"{today}:{n + 1}")  # xato bo'lsa ham hisoblanadi (har daqiqa qayta urinib spam qilmasin)
    agent.set_meta("ask_at", now.isoformat(timespec="minutes"))
    order = [person_question, self_question] if now.toordinal() % 2 else [self_question, person_question]
    for f in [mute_question] + order:
        q = await f()
        if q:
            text, rows = q
            await context.bot.send_message(owner_id, text, reply_markup=InlineKeyboardMarkup(rows) if rows else None)
            agent.set_meta("checkin_at", now.replace(tzinfo=None).isoformat(timespec="minutes"))  # checkin darhol ketidan kelmasin
            return


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not agent.is_owner(update):
        return
    _, rid, choice = q.data.split(":")
    with agent.db() as conn:
        row = conn.execute("SELECT key, name FROM ask_log WHERE id=?", (int(rid),)).fetchone()
    if not row:
        return
    name = row["name"]
    if row["key"].startswith("mute:"):
        if choice == "1":
            agent.set_meta("assign_mute", json.dumps(sorted(set(muted()) | {name}), ensure_ascii=False))
            note = f"🔕 {name} xabarlari endi tekshirilmaydi"
        else:
            note = "👌 Tekshirishda davom etaman"
    elif choice == "skip":
        note = "⏭ O'tkazildi"
    elif ROLES[int(choice)] == "Boshqa":
        pending(f"{name} sizga kim?")
        note = f"✍️ {name} sizga kimligini yozib yuboring"
    else:
        fact = f"{name}: {ROLES[int(choice)].lower()}"
        with agent.db() as conn:
            conn.execute("INSERT OR IGNORE INTO fact (topic, text, at) VALUES ('odamlar', ?, ?)",
                         (fact, agent.now_local().date().isoformat()))
        note = f"🧠 Eslab qoldim: {fact}"
    await q.edit_message_text(q.message.text + f"\n\n{note}")


agent.INITS.append(init)


def register(app):
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ask:"))
