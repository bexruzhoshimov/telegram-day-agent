"""Menga berilgan topshiriqlar: shaxsiy chatlar va guruhda menga qaratilgan xabarlar -> tasdiq tugmasi -> vazifa.
Matn -> avval Groq (tez, arzon), ovozli -> avval Gemini (Whisper o'zbekchani buzib yozardi). Faqat userning o'z AI
kalitlari bilan: har kiruvchi xabar tekshiriladi, admin zaxirasi limiti bunga sarflanmasin."""
import base64
import json
import logging
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes
from telethon import events
from telethon.utils import get_display_name

import agent
import gemini
import life

log = logging.getLogger("day-agent.assign")
MIN_LEN = 8          # "ok", "rahmat" kabi qisqa xabarlar AI'ga yuborilmaydi
app = None

PROMPT = """Today is {now} (Asia/Tashkent). {who} sent this message to the user{where}:
\"\"\"{text}\"\"\"

Is the sender asking or assigning the user to DO something (a task, request, instruction, errand, deadline)?
Not a task: greetings, thanks, small talk, questions that only need an answer, news, ads, the sender's own plans.

Known facts about the user:
{facts}

The user's past decisions on suggested tasks (learn their taste; REJECTED means do not suggest such messages):
{examples}

Return JSON only: {{"task": true/false, "text": "...", "due_at": "..."}}
- text: the task as a short Uzbek phrase in Latin script (max 100 chars), "" if not a task.
- due_at: deadline as YYYY-MM-DDTHH:MM if the message gives a date or time (use 23:59 when only a day is given), else "".
  Uzbek "soat 1".."soat 7" without "ertalab"/"tong" means afternoon/evening (soat 5 = 17:00).
- Their past decisions override the general rules: if the user REJECTED a similar message (same kind of request, especially
  from the same person), return task=false. Only kinds of requests the user ADDED or never judged can be tasks."""


TEXT_SCHEMA = {"type": "OBJECT", "properties": {"task": {"type": "BOOLEAN"}, "text": {"type": "STRING"},
                                                "due_at": {"type": "STRING"}}, "required": ["task", "text", "due_at"]}
VOICE_SCHEMA = {"type": "OBJECT", "properties": {"transcript": {"type": "STRING"}, "task": {"type": "BOOLEAN"},
                                                 "text": {"type": "STRING"}, "due_at": {"type": "STRING"}},
                "required": ["transcript", "task", "text", "due_at"]}


def build_prompt(who: str, where: str, text: str) -> str:
    """PROMPT + faktlar + oxirgi 15 ta tugma qarori (bot shu misollardan o'rganadi)."""
    with agent.db() as conn:
        rows = conn.execute("SELECT who, msg, task, ok FROM assign_ex ORDER BY id DESC LIMIT 15").fetchall()
    examples = "\n".join(f"- {r['who']}: «{r['msg']}» -> " + (f"ADDED: {r['task']}" if r["ok"] else "REJECTED")
                         for r in reversed(rows)) or "(none yet)"
    return PROMPT.format(now=f"{agent.now_local():%Y-%m-%d %A %H:%M}", who=who, where=where, text=text,
                         facts=life.context_text(), examples=examples)


async def voice_extract(m, who: str, where: str) -> dict:
    """Bitta Gemini so'rovi: ovozni o'zbekcha yozib oladi va topshiriqni ajratadi."""
    audio = await m.download_media(bytes)
    prompt = build_prompt(who, where, "(the attached voice message, usually Uzbek)")
    prompt += "\n- transcript: the exact words of the voice message in Uzbek Latin script."
    out = await gemini.gemini([{"inline_data": {"mime_type": m.voice.mime_type or "audio/ogg",
                                                "data": base64.b64encode(audio).decode()}}, {"text": prompt}], VOICE_SCHEMA,
                              own_only=True)
    return json.loads(out)


async def extract(who: str, where: str, text: str) -> dict:
    prompt = build_prompt(who, where, text[:3000])
    return json.loads(await gemini.gemini([{"text": prompt}], TEXT_SCHEMA, own_only=True, first="groq"))


async def on_message(event):
    m = event.message
    owner = agent.UID.get()
    if m.out or not agent.on("assign") or not (m.is_private or m.mentioned):  # guruhda: faqat @mention yoki menga reply
        return
    sender = await m.get_sender()
    if not sender or getattr(sender, "bot", False):
        return
    who = get_display_name(sender)
    if who in json.loads(agent.get_meta("assign_mute") or "[]"):  # ask.py: "tekshirmay qo'y" deyilgan odamlar
        return
    text = (m.raw_text or "").strip()
    if not m.voice and len(text) < MIN_LEN:
        return
    try:
        with agent.db() as conn:
            if not conn.execute("INSERT OR IGNORE INTO seen (key) VALUES (?)", (f"as:{m.chat_id}:{m.id}",)).rowcount:
                return
        group = "" if m.is_private else get_display_name(await m.get_chat())
        where = f' in the group "{group}"' if group else ""
        if m.voice:
            res = await voice_extract(m, who, where)
            text = (res.get("transcript") or "").strip()
        else:
            res = await extract(who, where, text)
    except Exception:
        log.exception("assign: %s:%s", m.chat_id, m.id)
        return
    task, due = (res.get("text") or "").strip()[:120], (res.get("due_at") or "").strip()
    if not res.get("task") or not task:
        return
    try:
        due = datetime.fromisoformat(due).replace(tzinfo=None).isoformat(timespec="minutes") if due else ""
    except ValueError:
        due = ""
    key = f"{m.chat_id}_{m.id}"
    app.bot_data.setdefault("assign", {})[key] = {"text": task, "who": who, "due": due, "msg": " ".join(text.split())[:150]}
    body = f"📌 {task}\n👤 {who}" + (f", {group}" if group else "")
    if due:
        body += f"\n⏰ Muddat: {datetime.fromisoformat(due):%d.%m %H:%M}"
    body += f"\n{'🎤' if m.voice else '💬'} «{text[:300]}»"
    app.bot_data["assign"][key]["uid"] = owner
    await app.bot.send_message(owner, body, reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Qo'sh", callback_data=f"assign:add:{key}"),
        InlineKeyboardButton("❌ Kerakmas", callback_data=f"assign:no:{key}")]]))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    _, action, key = q.data.split(":", 2)
    p = context.bot_data.get("assign", {}).pop(key, None)
    if not p or p.get("uid") != update.effective_user.id:
        return await q.edit_message_text(q.message.text + "\n\n(eskirgan so'rov)")
    now = agent.now_local().isoformat(timespec="minutes")
    with agent.db() as conn:  # har qaror misol bo'lib qoladi
        conn.execute("INSERT INTO assign_ex (at, who, msg, task, ok) VALUES (?, ?, ?, ?, ?)",
                     (now, p["who"], p.get("msg", ""), p["text"], int(action == "add")))
    if action == "no":
        return await q.edit_message_text(q.message.text + "\n\n✖️ Qo'shilmadi (eslab qoldim)")
    with agent.db() as conn:
        cur = conn.execute("INSERT INTO items (kind, text, due_at, created_at) VALUES ('task', ?, ?, ?)",
                           (f"{p['text']} ({p['who']})", p["due"] or None, now))
        note = f"✓ Vazifa #{cur.lastrowid} qo'shildi"
        if p["due"]:
            remind = datetime.fromisoformat(p["due"]) - timedelta(hours=1)
            if remind.isoformat(timespec="minutes") > now:
                conn.execute("INSERT INTO items (kind, text, due_at, created_at) VALUES ('reminder', ?, ?, ?)",
                             (f"1 soatdan keyin muddat: {p['text']} ({p['who']})", remind.isoformat(timespec="minutes"), now))
                note += f", eslatma {remind:%d.%m %H:%M} da"
    await q.edit_message_text(q.message.text + f"\n\n{note}")


def init():
    with agent.db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS assign_ex (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, who TEXT, "
                     "msg TEXT, task TEXT, ok INTEGER)")


agent.INITS.append(init)


def register(application):
    global app
    app = application
    application.add_handler(CallbackQueryHandler(on_button, pattern=r"^assign:"))


def attach(uid: int, client):
    client.add_event_handler(tg_user.bound(uid, on_message), events.NewMessage(incoming=True))


import tg_user  # noqa: E402
