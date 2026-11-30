"""Kun rejalashtiruvchi Telegram bot (ko'p userli): dars jadvali + vazifa/eslatma + ovozli boshqaruv.
Har user o'z bazasida (users/<id>/data.db); joriy user — UID (contextvar), har update/tick uchun o'rnatiladi."""
import asyncio
import base64
import gc
import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.constants import ChatAction
from telegram.error import NetworkError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

# ---------- CONFIG ----------
BASE = Path(__file__).parent.resolve()
if (BASE / ".env").exists():
    for line in (BASE / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))

BOT_TOKEN = os.environ["BOT_TOKEN"]
TZ = ZoneInfo("Asia/Tashkent")
PLAN_AT = "21:30"  # kechki sarhisob + ertangi reja
SEMESTER_END = date(2026, 12, 27)  # shundan keyin dars yo'q
DB: Path | None = None  # testlar uchun: o'rnatilsa hamma user shu bazani ishlatadi
UID: ContextVar[int] = ContextVar("uid")
INITS = []  # har user bazasida jadval yaratuvchi funksiyalar (modullar qo'shadi)
LESSONS: dict[int, list] = {}
HISTORY: dict[int, list[str]] = {}  # oxirgi 4 ta savol-javob, qisqa davom savollarni tushunish uchun
_ready: set[int] = set()
_TT = {"at": 0.0, "items": []}  # ilmvaqti.uz javobi: hamma user uchun bitta, 10 daqiqa keshda
DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
DAY_NAMES = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]
log = logging.getLogger("day-agent")


def now_local() -> datetime:
    return datetime.now(TZ).replace(tzinfo=None)


# ---------- USER ----------
def udir(uid: int | None = None) -> Path:
    return BASE / "users" / str(uid or UID.get())


def set_user(uid: int):
    """Joriy userni o'rnatadi; birinchi marta bo'lsa papkasi va jadvallarini yaratadi."""
    UID.set(uid)
    if uid not in _ready:
        udir(uid).mkdir(parents=True, exist_ok=True)
        for init in INITS:
            init()
        _ready.add(uid)


def forget(uid: int):
    _ready.discard(uid)
    LESSONS.pop(uid, None)
    HISTORY.pop(uid, None)


async def for_users(fn, *args):
    """fn(uid, *args) har aktiv user uchun parallel, har biri o'z kontekstida (UID aralashmaydi); xato boshqasiga tegmaydi."""
    async def one(uid):
        set_user(uid)
        try:
            await fn(uid, *args)
        except Exception:
            log.exception("%s: user %s", fn.__name__, uid)
    await asyncio.gather(*(one(u) for u in accounts.active_ids()))


def groups() -> list[str]:
    return json.loads(get_meta("groups") or "[]")


def off() -> list[str]:
    """Sozlamada o'chirilgan bildirishnomalar (accounts.NOTIFY kalitlari)."""
    return json.loads(get_meta("off") or "[]")


def on(key: str) -> bool:
    return key not in off()


# ---------- DB ----------
@contextmanager
def db():
    """`with db() as conn:` — oxirida saqlaydi (xatoda bekor qiladi) va ulanishni yopadi."""
    conn = sqlite3.connect(DB or udir() / "data.db", timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT, text TEXT, due_at TEXT,
                done INTEGER DEFAULT 0, notified INTEGER DEFAULT 0, created_at TEXT, gid TEXT
            );
        """)
        if "gid" not in [c["name"] for c in conn.execute("PRAGMA table_info(items)")]:
            conn.execute("ALTER TABLE items ADD COLUMN gid TEXT")  # Google Tasks id


def get_meta(key: str) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(key: str, value: str):
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def open_items() -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT id, kind, text, due_at FROM items WHERE done=0 ORDER BY kind, due_at IS NULL, due_at, id"
        ).fetchall()


def journal(day: date) -> str:
    with db() as conn:
        rows = conn.execute("SELECT at, cat, text FROM activity WHERE at LIKE ? ORDER BY at, id", (day.isoformat() + "%",)).fetchall()
    return "\n".join(f"{r['at'][11:16]} [{r['cat']}] {r['text']}" for r in rows) or "(yozuv yo'q)"


def fmt_items(rows) -> str:
    if not rows:
        return "(yo'q)"
    return "\n".join(
        f"#{r['id']} [{r['kind']}] {r['text']}" + (f" ({r['due_at']})" if r["due_at"] else "") for r in rows
    )


# ---------- TIMETABLE ----------
async def fetch_timetable() -> list[dict]:
    """Joriy userning guruhlari bo'yicha jadval; olinmasa keshdan. Natija LESSONS ga ham yoziladi."""
    cache, mine = udir() / "timetable.json", groups()
    try:
        if time.time() - _TT["at"] > 600:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get("https://www.ilmvaqti.uz/api/timetable", headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
            _TT.update(at=time.time(), items=resp.json()["items"])
        res = [
            {"day": i["day_of_week"], "start": i["time_start"], "end": i["time_end"],
             "subject": i["subject_name"].split(" | ")[-1], "room": i.get("room_name") or "",
             "teacher": i.get("teacher_name") or "", "with": [g for g in i.get("group_names", []) if g not in mine]}
            for i in _TT["items"]
            if any(g in mine for g in i.get("group_names", []))
        ]
        res.sort(key=lambda x: (DAYS.index(x["day"]), x["start"]))
        cache.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.warning("Jadval olinmadi, keshdan o'qiladi: %s", e)
        res = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else []
    LESSONS[UID.get()] = res
    return res


def lessons() -> list[dict]:
    """Joriy userning dars jadvali (xotiradan, bo'lmasa keshdan)."""
    uid = UID.get()
    if uid not in LESSONS:
        cache = udir() / "timetable.json"
        LESSONS[uid] = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else []
    return LESSONS[uid]


def lessons_on(lessons: list[dict], d: date) -> list[dict]:
    return [l for l in lessons if l["day"] == DAYS[d.weekday()]] if d <= SEMESTER_END else []


def fmt_lessons(lessons: list[dict]) -> str:
    if not lessons:
        return "dars yo'q"
    return "\n".join(f"{l['start']}-{l['end']} {l['subject']} ({l['room']})" for l in lessons)


def fmt_week(lessons: list[dict], start: date) -> str:
    out = []
    for i in range(7):
        d = start + timedelta(days=i)
        out.append(f"{d.isoformat()} {DAY_NAMES[d.weekday()]}:\n{fmt_lessons(lessons_on(lessons, d))}")
    return "\n\n".join(out)


# ---------- GEMINI ----------
INTENT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "reply": {"type": "STRING"},
        "actions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "type": {"type": "STRING", "enum": ["add_task", "add_reminder", "complete", "delete", "log", "improve",
                                                       "tx_note", "finance_report", "send_message",
                                                       "youtube", "add_event", "mail", "find_file",
                                                       "cash", "debt", "set_budget", "learn", "lessons", "remember", "analyze", "name_place", "cinema"]},
                    "text": {"type": "STRING"},
                    "due_at": {"type": "STRING"},
                    "item_id": {"type": "INTEGER"},
                    "target": {"type": "STRING"},
                },
                "required": ["type", "item_id", "due_at", "target", "text"],
                "propertyOrdering": ["type", "item_id", "due_at", "target", "text"],
            },
        },
    },
    "required": ["reply", "actions"],
}

INSTRUCTION = """You are the personal planner assistant of a university student (the user; name in CONTEXT). The user writes
or speaks Uzbek (sometimes Russian/English). Decide what the user wants from the message (text or voice).
- add_reminder: the user wants to be notified at a specific time. due_at is required, format YYYY-MM-DDTHH:MM,
  local Tashkent time. Resolve relative words (bugun, ertaga, indinga, juma kuni, 2 soatdan keyin) from the current datetime.
- add_task: something the user has to do. If the user names a deadline ("juma kunigacha", "ertagacha", "dushanbaga"),
  put it in due_at (use 23:59 when only a day is given); otherwise due_at is "".
- log: the user tells what the user is doing, what the user did, where the user is or where the user is going (a diary entry; also their answer
  to a check-in question). text = what the user said, concise. If the user says the user finished an existing open item, use complete too.
- complete / delete: the user refers to an existing open item; set item_id from the list below.
- improve: the user asks for a capability this bot does not have yet. The bot can ONLY: keep tasks, reminders and a diary,
  answer from the timetable, make a day plan, give advice in "reply", plus the Telegram account actions listed
  at the end. Anything else (news, Odoo tasks, music, writing emails...) is missing. text = a precise,
  self-contained feature request in Uzbek for the developer: what the user wants, example phrases the user would say, the expected
  bot behaviour, data sources or accounts needed, open questions. reply = one line saying the feature is missing.
- A photo: read what is on it. Homework or board notes -> add_task; an event poster or announcement -> add_event;
  a receipt -> tx_note for the matching card transaction, or log; anything else -> describe it briefly in "reply".
- General talk and requests for advice (mood, what to watch or listen to, study tips) are answered in "reply".
- Questions (schedule, free time, open tasks, what to do now) are answered in "reply" from the context, with no actions.
- One message may contain several actions.
- Fill every field of an action: item_id is 0, due_at and target are "" when they do not apply.
- If the request is unclear, or a reminder has no time, do NOT guess: return no actions and ask one short question in "reply".
"text" of an item is a short clean phrase in Uzbek using only their own words, nothing added. "reply" is short, Uzbek, plain text without markdown;
do not repeat the details of the actions in it, they are confirmed separately."""


IMPROVE_HEAD = """🛠 Bu imkoniyat hali yo'q. Quyidagi promptni Claude Code'ga tashlang:

Loyiha: ~/day-agent (ko'p userli Telegram kun-agent: python-telegram-bot + Telethon + Gemini + SQLite, modullar).
Avval `git pull`, keyin agent.py va kerakli modulni o'qi. Mavjud uslubni saqla: yangi imkoniyat = INTENT_SCHEMA'ga
action turi + INSTRUCTION'ga qoida + handle_actions'da tarmoq (kerak bo'lsa tick'da jadval ishi). Ortiqcha
abstraktsiya qo'shma, .env dagi kalitlarni chiqarma. Test yoz, testlar o'tsin, commit + push, keyin serverda
git pull va .deploy orqali deploy qil. Vazifa:

"""


def build_context(lessons: list[dict]) -> str:
    now = now_local()
    return (
        f"User's name: {accounts.name()}\nCurrent datetime (Asia/Tashkent): {now:%Y-%m-%dT%H:%M}, {DAY_NAMES[now.weekday()]}\n\n"
        f"Lessons, next 7 days:\n{fmt_week(lessons, now.date())}\n\n"
        f"Open items:\n{fmt_items(open_items())}\n\n"
        f"Today's diary (what the user did so far):\n{journal(now.date())}\n\n"
        f"Weather: {get_meta('weather') or 'unknown'}\n\nKnown facts about them:\n{life.context_text()}{ask.context_text()}"
    )


async def understand(lessons: list[dict], user_parts: list) -> dict:
    head = {"text": f"{INSTRUCTION}{insight.style_text()}{finance.INSTRUCTION}{learn.INSTRUCTION}{daily.INSTRUCTION}{life.INSTRUCTION}{tg_user.INSTRUCTION}{youtube.INSTRUCTION}{cinema.INSTRUCTION}{google_api.INSTRUCTION}\n\nCONTEXT\n{build_context(lessons)}"
                    f"{finance.context_text()}{google_api.context_text()}\n\nPrevious turns, oldest first (use them only to resolve short follow-ups such as 'bugungachi', 'uni ham'; a follow-up keeps the topic of the previous turn):\n{chr(10).join(HISTORY.get(UID.get(), [])) or '(none)'}\n\nUSER MESSAGE:"}
    return json.loads(await gemini([head] + user_parts, INTENT_SCHEMA))


async def make_plan(lessons: list[dict], d: date) -> str:
    prompt = f"""Build a realistic day plan in Uzbek for {d.isoformat()} ({DAY_NAMES[d.weekday()]}).
Current datetime: {now_local():%Y-%m-%dT%H:%M}.

Lessons that day (fixed blocks, cannot move):
{fmt_lessons(lessons_on(lessons, d))}

Calendar events that day (also fixed):
{google_api.events_on(d) or "(none)"}

Open items:
{fmt_items(open_items())}

Rules:
- place open tasks into the free gaps; hardest task into the longest gap; overdue and nearest deadline first
- at most 5-7 tasks; keep 12:20-13:30 free for lunch; nothing after 23:00; allow travel time after lessons
- list reminders whose time falls on that date at their exact time
- if there are no open tasks, say so and show only lessons and free windows
- plain text, one line per time range like "15:30-17:00 ...", short, no markdown symbols (no ** or #)
- end with one line of advice about the main priority of the day"""
    return await gemini([{"text": prompt}])


# ---------- ACTIONS ----------
def apply_actions(result: dict) -> list[str]:
    out = []
    created = now_local().isoformat(timespec="minutes")
    with db() as conn:
        for act in result.get("actions") or []:
            kind, text = act.get("type"), (act.get("text") or "").strip()
            if kind == "improve" and text:  # admin'niki: bot kodini o'zi yozadi (selfedit), boshqalarniki adminga taklif
                out.append("🛠 Bu imkoniyat hali yo'q — kodini o'zim yozib ko'raman, tayyor bo'lgach o'zgarishni ko'rsataman."
                           if accounts.is_admin() else "💡 Bu imkoniyat hali yo'q — taklifingiz adminga yuborildi.")
                continue
            if kind in ("add_task", "add_reminder", "log") and len(text) > 300:  # model ba'zan matn maydoniga o'z mulohazasini to'kadi
                out.append("⚠ tushunarsiz javob, qaytadan ayting")
                continue
            due_at, item_id = (act.get("due_at") or "").strip() or None, act.get("item_id")
            if due_at:
                try:
                    due_at = datetime.fromisoformat(due_at).replace(tzinfo=None).isoformat(timespec="minutes")
                except ValueError:
                    due_at = None
            if kind == "add_task" and text:
                cur = conn.execute("INSERT INTO items (kind, text, due_at, created_at) VALUES ('task', ?, ?, ?)",
                                   (text, due_at, created))
                out.append(f"✓ Vazifa #{cur.lastrowid}: {text}" + (f" (muddat: {due_at})" if due_at else ""))
            elif kind == "add_reminder" and text:
                if not due_at:
                    out.append(f"⚠ vaqt aniqlanmadi: {text}")
                    continue
                cur = conn.execute("INSERT INTO items (kind, text, due_at, created_at) VALUES ('reminder', ?, ?, ?)",
                                   (text, due_at, created))
                out.append(f"⏰ Eslatma #{cur.lastrowid}: {due_at.replace('T', ' ')} — {text}")
            elif kind == "log" and text:
                conn.execute("INSERT INTO items (kind, text, done, created_at) VALUES ('log', ?, 1, ?)", (text, created))
                out.append(f"📝 Yozildi: {text}")
            elif kind in ("complete", "delete"):
                row = conn.execute("SELECT text FROM items WHERE id=? AND done=0 AND kind!='log'", (item_id,)).fetchone()
                if not row:
                    out.append(f"⚠ #{item_id} topilmadi")
                elif kind == "complete":
                    conn.execute("UPDATE items SET done=1 WHERE id=?", (item_id,))
                    out.append(f"✓ Yopildi #{item_id}: {row['text']}")
                else:
                    conn.execute("UPDATE items SET done=1, notified=1 WHERE id=?", (item_id,))  # Google Tasks'da ham yopiladi
                    out.append(f"🗑 O'chirildi #{item_id}: {row['text']}")
    return out


# ---------- BOT ----------
def is_owner(update: Update) -> bool:
    """accounts.gate faqat tasdiqlangan userni o'tkazadi va UID ni o'rnatadi."""
    return UID.get(None) is not None


async def send(bot, chat_id: int, text: str):
    text = text.strip() or "(bo'sh javob)"
    for i in range(0, len(text), 4000):
        await bot.send_message(chat_id=chat_id, text=text[i:i + 4000])


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    rows = open_items()
    tasks = [r for r in rows if r["kind"] == "task"]
    reminders = [r for r in rows if r["kind"] == "reminder"]
    await send(context.bot, update.effective_chat.id,
               f"📋 Vazifalar:\n{fmt_items(tasks)}\n\n⏰ Eslatmalar:\n{fmt_items(reminders)}")


async def plan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    try:
        await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
        tomorrow = now_local().date() + timedelta(days=1)
        plan = await make_plan(lessons(), tomorrow)
        await send(context.bot, update.effective_chat.id, f"📅 Ertangi reja ({tomorrow}):\n\n{plan}")
    except Exception as e:
        log.exception("plan_cmd")
        await update.message.reply_text(f"Xato: {str(e)[:300]}")


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    today = now_local().date()
    due = [r for r in open_items() if r["due_at"] and r["due_at"][:10] <= today.isoformat()]
    await send(context.bot, update.effective_chat.id,
               daily.lessons_card(lessons(), today) +
               f"\n\n📌 Bugungi va muddati o'tgan:\n{fmt_items(due)}")


async def day_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_owner(update):
        await send(context.bot, update.effective_chat.id, f"📝 Bugungi kundalik:\n{journal(now_local().date())}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not is_owner(update) or not msg:
        return
    try:
        await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
        att = msg.voice or msg.audio or (msg.photo[-1] if msg.photo else None)
        if att:
            data = await (await att.get_file()).download_as_bytearray()
            mime = "image/jpeg" if msg.photo else att.mime_type or "audio/ogg"
            note = msg.caption or "(rasm)" if msg.photo else "(ovozli xabar — avval nima deyilganini tushun)"
            parts = [{"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}, {"text": note}]
        else:
            if (await tglogin.on_text(update, context) or await admin.on_text(update, context)
                    or await accounts.on_text(update, context)):
                return  # login kodi/parol, sozlamadagi kutilgan javob yoki menyu tugmasi
            added = await add_keys(msg.text)  # xabarda AI kalit bo'lsa: saqlaydi, AI'ga yubormaydi
            if added:
                try:
                    await msg.delete()  # kalit chatda ochiq qolmasin
                except Exception:
                    pass
                return await send(context.bot, update.effective_chat.id, added)
            parts = [{"text": msg.text}]
        result = await understand(lessons(), parts)
        lines = [result.get("reply") or ""] + apply_actions(result) + finance.handle_actions(result)
        lines += await tg_user.handle_actions(result, context)
        await learn.handle_actions(result, context, update.effective_chat.id)
        lines += daily.handle_actions(result, lessons())
        lines += await life.handle_actions(result, lessons())
        lines += await youtube.handle_actions(result) + await cinema.handle_actions(result) + await google_api.handle_actions(result)
        await send(context.bot, update.effective_chat.id, "\n".join(l for l in lines if l))
        for a in result.get("actions") or []:
            if a.get("type") == "improve" and a.get("text"):
                if accounts.is_admin():
                    asyncio.create_task(selfedit.start(context.bot, UID.get(), a["text"]))
                else:
                    await admin.notify(context.bot, f"💡 Taklif — {accounts.name()} ({UID.get()}):\n{a['text']}")
        hist = HISTORY.setdefault(UID.get(), [])
        hist[:] = hist[-3:] + [f"The user: {msg.text or '(voice/photo)'} -> actions {json.dumps(result.get('actions'), ensure_ascii=False)[:300]}; bot: {' '.join(l for l in lines if l)[:200]}"]
    except Exception as e:
        log.exception("handle_message")
        await msg.reply_text(f"Xato: {str(e)[:300]}")


# ---------- SCHEDULER ----------
BUSY: dict[int, asyncio.Task] = {}  # uid -> hali tugamagan user_tick (sekin AI javobi)


async def tick(context: ContextTypes.DEFAULT_TYPE):
    """Eslatmalar har daqiqa hammaga. Qolgan ishlar (AI) user bo'yicha fonda: biri sekin bo'lsa (Gemini 503 bilan
    6 daqiqa kutgan), tick 45 soniyadan keyin qaytadi, o'sha user keyingi daqiqalarda tugaguncha o'tkazib yuboriladi."""
    await tglogin.cleanup()
    await selfedit.check_result(context.bot)
    now = now_local()
    await for_users(remind, context, now)
    for uid in accounts.active_ids():
        if uid not in BUSY:
            BUSY[uid] = asyncio.create_task(background_tick(uid, context, now))
    if BUSY:
        await asyncio.wait(list(BUSY.values()), timeout=45)
    if now_local().minute % 10 == 0:  # Python 3.14 GC sikllarni kech yig'adi: RAM sutkada ~350 MB gacha o'sib OOM bo'lardi
        gc.collect()


async def background_tick(uid: int, context, now: datetime):
    set_user(uid)
    try:
        await user_tick(uid, context, now)
    except Exception:
        log.exception("user_tick: user %s", uid)
    finally:
        BUSY.pop(uid, None)


async def remind(owner_id: int, context, now: datetime):
    try:  # eslatmalar (Mac uxlab qolgan bo'lsa, uyg'onganda kechikkanlari ham ketadi)
        with db() as conn:
            rows = conn.execute(
                "SELECT id, text, due_at FROM items WHERE kind='reminder' AND done=0 AND notified=0 AND due_at<=?",
                (now.isoformat(timespec="minutes"),),
            ).fetchall()
        for r in rows:
            late = (now - datetime.fromisoformat(r["due_at"])).total_seconds() > 300
            await send(context.bot, owner_id,
                       f"⏰ {r['text']}" + (f" (kechikkan, {r['due_at'].replace('T', ' ')})" if late else ""))
            with db() as conn:
                conn.execute("UPDATE items SET notified=1, done=1 WHERE id=?", (r["id"],))
    except Exception:
        log.exception("tick: eslatmalar")


async def user_tick(owner_id: int, context, now: datetime):
    in_lesson = any(l["start"] <= f"{now:%H:%M}" < l["end"] for l in lessons_on(lessons(), now.date()))
    for key, job in (("", tg_user.tick), ("youtube", youtube.tick), ("brief", daily.tick), ("learn", learn.tick),
                     ("checkin", life.tick), ("ask", ask.tick), ("google", google_api.tick), ("dashboard", insight.tick)):
        if key and not on(key):
            continue
        try:  # 2. modullar: biri yiqilsa qolganlari ishlayveradi
            if job in (tg_user.tick,):
                await job(context, now, in_lesson)
            elif job in (youtube.tick, daily.tick):
                await job(context, now, owner_id)
            else:
                await job(context, now, owner_id, in_lesson)
        except Exception:
            log.exception("tick: %s", job.__module__)

    try:  # 4. kechki sarhisob + ertangi reja + jadval o'zgarishini tekshirish
        today = now.date().isoformat()
        if f"{now:%H:%M}" >= PLAN_AT and get_meta("last_plan") != today and on("plan"):
            set_meta("last_plan", today)  # avval belgilanadi: AI xato bersa ham har daqiqa qayta yuborilmaydi
            tt = await fetch_timetable()
            tt_hash = hashlib.sha1(json.dumps(tt, sort_keys=True).encode()).hexdigest()
            old_hash = get_meta("tt_hash")
            if tt and old_hash and old_hash != tt_hash:
                await send(context.bot, owner_id, f"📅 Dars jadvali o'zgardi!\n\n{fmt_week(tt, now.date())}")
            if tt:
                set_meta("tt_hash", tt_hash)
            await send(context.bot, owner_id,
                       f"🌙 Kun sarhisobi\n\nBugungi kundalik:\n{journal(now.date())}\n\n"
                       f"Ochiq qolgan:\n{fmt_items(open_items())}\n\n"
                       "Bugun yana nimalar qildingiz? Nimasi bitdi, nimasi qoldi? Yozing yoki ovozli ayting.")
            await life.evening(context.bot, owner_id, tt, now)
            tomorrow = now.date() + timedelta(days=1)
            await send(context.bot, owner_id,
                       f"📅 Ertangi reja ({tomorrow}):\n\n{await make_plan(tt, tomorrow)}")
    except Exception:
        log.exception("tick: kechki reja")


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, NetworkError):  # Telegram tomonidagi vaqtinchalik uzilish: PTB o'zi qayta urinadi
        return log.warning("Telegram tarmoq: %s", context.error)
    u = getattr(update, "effective_user", None)
    log.error("PTB xato (user %s)", u.id if u else "-", exc_info=context.error)
    if u and getattr(update, "effective_chat", None):
        try:
            await context.bot.send_message(update.effective_chat.id, "⚠ Kutilmagan xato. Admin xabardor qilindi.")
        except Exception:
            pass


async def post_init(app: Application):
    accounts.init()
    accounts.migrate()
    admin.setup(app)

    async def load(uid):
        log.info("User %s: %d ta dars", uid, len(await fetch_timetable()))
    await for_users(load)
    await tg_user.start(app)
    (BASE / ".alive").touch()  # day-agent-deploy shunga qarab yangi kod ishga tushdi deb biladi


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # aks holda bot token URL bilan log'ga tushadi
    INITS.insert(0, init_db)
    app = (Application.builder().token(BOT_TOKEN).concurrent_updates(True)
           .post_init(post_init).post_shutdown(tg_user.stop).build())
    accounts.register(app)
    admin.register(app)
    tglogin.register(app)
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("plan", plan_cmd))
    app.add_handler(CommandHandler("today", today_cmd))
    app.add_handler(CommandHandler("day", day_cmd))
    finance.register(app)
    learn.register(app)
    life.register(app)
    ask.register(app)
    insight.register(app)
    assign.register(app)
    selfedit.register(app)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.PHOTO, handle_message))
    app.job_queue.run_repeating(tick, interval=60, first=5)
    app.add_error_handler(on_error)
    app.run_polling()


import accounts  # noqa: E402  (bu modullar agent'ni import qiladi, shuning uchun oxirida)
import admin  # noqa: E402
import tglogin  # noqa: E402
import tg_user  # noqa: E402
import ask  # noqa: E402
import assign  # noqa: E402
import cinema  # noqa: E402
import daily  # noqa: E402
import finance  # noqa: E402
import google_api  # noqa: E402
import insight  # noqa: E402
import selfedit  # noqa: E402
import learn  # noqa: E402
import life  # noqa: E402
import youtube  # noqa: E402
from gemini import add_keys, gemini  # noqa: E402

if __name__ == "__main__":
    import agent  # modul bitta nusxada yuklansin (tg_user ham shu nusxani ishlatadi)
    agent.main()
