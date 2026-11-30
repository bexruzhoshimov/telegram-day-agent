"""Userlarning Telegram akkauntlari (Telethon, har userga bitta klient): HUMO xarajatlar, guruhlardagi uy vazifalar,
javobsiz xabarlar, odamlarga xabar yuborish. Sessiyalar bot.db da shifrlangan (accounts)."""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.users import GetUsersRequest
from telethon.tl.types import InputUserSelf, UserStatusOffline, UserStatusOnline
from telethon.utils import get_display_name

import accounts
import agent
import assign
import finance
import life

log = logging.getLogger("day-agent.tg")
HUMO = "HUMOcardbot"
UNANSWERED_HOURS = range(9, 23, 2)
CLIENTS: dict[int, TelegramClient] = {}
ONLINE: dict[int, bool] = {}  # uid -> hozir Telegram'da online (presence har daqiqa yangilaydi)
app = None

INSTRUCTION = """
More actions (these work through their own Telegram account):
- send_message: the user asks to write to a person ("Sardorga yoz: ...", "onamga ayt ..."). target = the person's name in
  base form without case endings (Sardorga -> Sardor) or @username. text = the exact message to send, written
  as if the user wrote it themselves, same language and tone the user used. The user confirms with a button before it is sent."""

TX_RE = re.compile(
    r"^\S+ (?P<kind>.+)\n(?P<sign>[➖➕]) (?P<amount>[\d.,]+) UZS\n📍 (?P<merchant>.+)\n💳 .+\n"
    r"🕓 (?P<t>\d\d:\d\d) (?P<d>\d\d\.\d\d\.\d{4})\n💰 (?P<bal>[\d.,]+) UZS"
)


def num(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def owner_id() -> int | None:
    return agent.UID.get(None)


def cl() -> TelegramClient | None:
    """Joriy userning Telethon klienti (ulanmagan bo'lsa None)."""
    return CLIENTS.get(agent.UID.get(None))


def new_client(session: str = "") -> TelegramClient:
    return TelegramClient(StringSession(session), accounts.API_ID, accounts.API_HASH,
                          device_model="Day Agent bot", system_version="server", app_version="1.0")


def bound(uid: int, fn):
    """Telethon hodisasi: joriy userni o'rnatib, fn ni chaqiradi."""
    async def handler(event):
        agent.set_user(uid)
        try:
            await fn(event)
        except Exception:
            log.exception("%s: user %s", fn.__name__, uid)
    return handler


def init():
    with agent.db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY)")


agent.INITS.append(init)


# ---------- HUMO: xarajatlar ----------
def save_tx(msg_id: int, text: str) -> dict | None:
    """Yangi tranzaksiyani yozadi. Tanilmasa yoki oldin yozilgan bo'lsa None."""
    m = TX_RE.search(text or "")
    if not m:
        return None
    tx = {
        "id": msg_id, "kind": m["kind"].strip(), "merchant": m["merchant"].strip(), "balance": num(m["bal"]),
        "amount": num(m["amount"]) * (-1 if m["sign"] == "➖" else 1),
        "at": datetime.strptime(f"{m['d']} {m['t']}", "%d.%m.%Y %H:%M").isoformat(timespec="minutes"),
    }
    with agent.db() as conn:
        cur = conn.execute("INSERT OR IGNORE INTO tx (id, at, amount, kind, merchant, balance) VALUES (?,?,?,?,?,?)",
                           (tx["id"], tx["at"], tx["amount"], tx["kind"], tx["merchant"], tx["balance"]))
        return tx if cur.rowcount else None


async def on_humo(event):
    tx = save_tx(event.id, event.raw_text)
    if tx and agent.on("humo"):
        await agent.send(app.bot, owner_id(), finance.on_new_tx(tx))


# ---------- Uy vazifalar: o'quv guruhlaridan, dars jadvaliga bog'lab ----------
# [chat_id, forum mavzu id, jadvaldagi fan nomining boshi, o'qituvchi ismidan bo'lak]; mavzu None = oddiy guruh.
# Har userning o'zi: meta "hw_sources". Admin uchun eski ro'yxat ko'chirilgan (accounts.migrate).


def hw_sources() -> dict:
    return {(c, t): (subj, teacher) for c, t, subj, teacher in json.loads(agent.get_meta("hw_sources") or "[]")}


HW_RE = re.compile(r"vazifa|topshiriq|homework|uyga|tayyorla|kelinglar|kelish|\btask|workbook|\bwb\b", re.I)
HW_STUDENT_RE = re.compile(r"uyga vazifa|uy vazifa|homework", re.I)  # kursdosh yozib qo'ygan vazifa


def next_lesson(subject: str, after: datetime) -> datetime | None:
    for i in range(8):
        d = after.date() + timedelta(days=i)
        for l in agent.lessons_on(agent.lessons(), d):
            start = datetime.fromisoformat(f"{d}T{l['start']}")
            if l["subject"].startswith(subject) and start > after:
                return start
    return None


async def hw_check(m) -> str | None:
    """Xabar uy vazifa bo'lsa vazifa yaratadi (muddat = fanning keyingi darsi) va xabar matnini qaytaradi."""
    top = None
    if m.reply_to and getattr(m.reply_to, "forum_topic", False):
        top = m.reply_to.reply_to_top_id or m.reply_to.reply_to_msg_id
    sources = hw_sources()
    src = sources.get((m.chat_id, top)) or sources.get((m.chat_id, None))
    if not src:
        return None
    subject, teacher = src
    text, name = (m.raw_text or "").strip(), (m.file.name if m.file and m.file.name else "")
    if m.out:  # o'zim fayl tashladim = topshirdim
        if not m.file:
            return None
        with agent.db() as conn:
            n = conn.execute("UPDATE items SET done=1 WHERE kind='task' AND done=0 AND text LIKE ? AND created_at<=?",
                             (f"[{subject}]%", m.date.astimezone(agent.TZ).replace(tzinfo=None).isoformat())).rowcount
        return f"✓ {subject}: {n} ta uy vazifa topshirildi deb belgilandi" if n else None
    sender = get_display_name(await m.get_sender()).lower() if m.sender_id else ""
    if teacher in sender:
        ok = HW_RE.search(f"{text} {name}")
    else:
        ok = not m.file and len(text) > 15 and "?" not in text and HW_STUDENT_RE.search(text)
    if not ok:
        return None
    when = m.date.astimezone(agent.TZ).replace(tzinfo=None)
    due = next_lesson(subject, when + timedelta(hours=6))  # dars oldidan tashlangan vazifa keyingi darsga
    with agent.db() as conn:
        new = conn.execute("INSERT OR IGNORE INTO seen (key) VALUES (?)", (f"hw:{m.chat_id}:{m.id}",)).rowcount
    if not new or (due and due < agent.now_local()):
        return None
    desc = " ".join(text.split())[:200] + (f" [{name}]" if name else "") + (" (rasm)" if m.photo else "")
    key, last = f"hw:{m.chat_id}:{subject}", agent.get_meta(f"hw:{m.chat_id}:{subject}")
    with agent.db() as conn:
        if last and abs(when - datetime.fromisoformat(last.split("|")[0])) < timedelta(minutes=15):
            conn.execute("UPDATE items SET text = text || ' + ' || ? WHERE id=?", (desc.strip(), last.split("|")[1]))
            return None  # o'qituvchi ketma-ket tashlagan fayllar bitta vazifa
        cur = conn.execute("INSERT INTO items (kind, text, due_at, created_at) VALUES ('task', ?, ?, ?)",
                           (f"[{subject}] {desc.strip()}", due.isoformat(timespec="minutes") if due else None,
                            when.isoformat(timespec="minutes")))
    agent.set_meta(key, f"{when.isoformat()}|{cur.lastrowid}")
    link = f"\nhttps://t.me/c/{str(m.chat_id)[4:]}/{m.id}" if str(m.chat_id).startswith("-100") else ""
    return (f"📚 Yangi uy vazifa — {subject}\n{desc.strip()}\n"
            f"Muddat: {f'{due:%d.%m %H:%M} darsigacha' if due else 'aniqlanmadi'}{link}")


async def on_study(event):
    note = await hw_check(event.message)
    if note and agent.on("homework"):
        await agent.send(app.bot, owner_id(), note)


async def hw_backfill(chats: list, days: int = 6):
    """Ishga tushganda oxirgi kunlardagi vazifalarni yig'adi; topshirilganlari o'zi yopiladi."""
    cutoff, before = datetime.now(timezone.utc) - timedelta(days=days), {r["id"] for r in agent.open_items()}
    for chat in chats:
        msgs = []
        async for m in cl().iter_messages(chat, limit=400):
            if m.date < cutoff:
                break
            msgs.append(m)
        for m in reversed(msgs):
            await hw_check(m)
    fresh = [r for r in agent.open_items() if r["id"] not in before]
    if fresh and agent.on("homework"):
        await agent.send(app.bot, owner_id(), "📚 Guruhlardan topilgan ochiq uy vazifalar:\n" + agent.fmt_items(fresh))


# ---------- Javobsiz xabarlar ----------
async def unanswered() -> str:
    now, lines = datetime.now(timezone.utc), []
    async for d in cl().iter_dialogs(limit=60):
        m = d.message
        if not m or m.out or not m.date:
            continue
        age = now - m.date
        private = d.is_user and not d.entity.bot and not d.entity.is_self and d.id != 777000
        mention = d.is_group and d.unread_mentions_count > 0
        if not (private or mention) or not timedelta(hours=2) <= age <= timedelta(hours=48):
            continue
        with agent.db() as conn:
            if not conn.execute("INSERT OR IGNORE INTO seen (key) VALUES (?)", (f"{d.id}:{m.id}",)).rowcount:
                continue
        body = (m.raw_text or "(media)").replace("\n", " ")[:90]
        lines.append(f"• {d.name}{' (mention)' if mention else ''}: \"{body}\" — {int(age.total_seconds() // 3600)} soat oldin")
    return "💬 Javob yozilmagan:\n" + "\n".join(lines) if lines else ""


# ---------- Odamlarga xabar yuborish (faqat tugma bilan tasdiqlangach) ----------
async def find_people(target: str) -> list:
    if target.startswith("@"):
        return [await cl().get_entity(target)]
    found = []
    async for d in cl().iter_dialogs(limit=400):
        if d.is_user and not d.entity.bot and target.lower() in (d.name or "").lower():
            found.append(d.entity)
            if len(found) == 5:
                break
    return found


async def ask_send(context, target: str, text: str) -> str:
    if not target or not text:
        return "⚠ Kimga va nima yozishni aniq ayting"
    people = await find_people(target)
    if not people:
        return f"⚠ \"{target}\" chatlar ichidan topilmadi"
    key = str(int(time.time() * 1000))
    context.bot_data.setdefault("pending", {})[key] = {"people": people, "text": text, "uid": owner_id()}
    rows = [[InlineKeyboardButton(f"✉️ {get_display_name(p)}" + (f" @{p.username}" if p.username else ""),
                                  callback_data=f"send:{key}:{i}")] for i, p in enumerate(people)]
    rows.append([InlineKeyboardButton("✖️ Bekor", callback_data=f"cancel:{key}")])
    await context.bot.send_message(owner_id(), f"Yuboriladigan xabar:\n\n{text}\n\nKimga yuboray?",
                                   reply_markup=InlineKeyboardMarkup(rows))
    return ""


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action, key, *rest = q.data.split(":")
    p = context.bot_data.get("pending", {}).pop(key, None)
    if not p or p["uid"] != update.effective_user.id or not cl():
        await q.edit_message_text("Bu so'rov eskirgan.")
    elif action == "cancel":
        await q.edit_message_text("✖️ Bekor qilindi.")
    else:
        person = p["people"][int(rest[0])]
        await cl().send_message(person, p["text"])
        await q.edit_message_text(f"✓ Yuborildi → {get_display_name(person)}:\n\n{p['text']}")


# ---------- agent.py bilan bog'lanish ----------
async def handle_actions(result: dict, context) -> list[str]:
    out = []
    for act in result.get("actions") or []:
        kind, text = act.get("type"), (act.get("text") or "").strip()
        if kind != "send_message":
            continue
        try:
            if not cl():
                out.append("⚠ Telegram akkaunt ulanmagan: ⚙️ Sozlamalar → 📱 Telegram")
            else:
                out.append(await ask_send(context, (act.get("target") or "").strip().rstrip(":"), text))
        except Exception as e:
            log.exception("handle_actions %s", kind)
            out.append(f"⚠ {kind}: {str(e)[:200]}")
    return out


async def presence(now: datetime):
    """O'z akkauntining online holatini kuzatadi: kechasi 3+ soat offline bo'lib, qayta online bo'lsa — uyqu deb yozadi."""
    st = (await cl()(GetUsersRequest([InputUserSelf()])))[0].status
    ONLINE[owner_id()] = isinstance(st, UserStatusOnline)
    seen = now if isinstance(st, UserStatusOnline) else (
        st.was_online.astimezone(agent.TZ).replace(tzinfo=None) if isinstance(st, UserStatusOffline) else None)
    prev = agent.get_meta("tg_seen")
    if not seen or (prev and seen.isoformat(timespec="minutes") <= prev):
        return
    agent.set_meta("tg_seen", seen.isoformat(timespec="minutes"))
    prev = prev and datetime.fromisoformat(prev)
    if prev and timedelta(hours=3) <= seen - prev <= timedelta(hours=14) and (prev.hour >= 20 or prev.hour < 6):
        note = life.add_sleep(prev, seen)
        if note:
            await agent.send(app.bot, owner_id(), note)


async def tick(context, now: datetime, in_lesson: bool):
    client = cl()
    if not client:
        return
    if not client.is_connected():  # Telethon noma'lum TL tip (TypeNotFoundError) da uziladi va o'zi qaytmaydi
        log.warning("User %s: Telethon uzilgan, qayta ulanilmoqda", owner_id())
        await client.connect()
    await presence(now)
    if in_lesson or not agent.on("unanswered"):
        return
    key = f"{now:%Y-%m-%d}-{now.hour}"
    if now.hour in UNANSWERED_HOURS and agent.get_meta("unanswered") != key:
        agent.set_meta("unanswered", key)
        text = await unanswered()
        if text:
            await agent.send(context.bot, owner_id(), text)


async def on_out(event):
    """O'zi yozgan har xabar soatlik hisobga qo'shiladi (matn saqlanmaydi) — kun faolligi uchun."""
    now = agent.now_local()
    with agent.db() as conn:
        conn.execute("INSERT INTO tg_stat (day, hour, sent, first, last) VALUES (?,?,1,?,?) ON CONFLICT(day, hour) "
                     "DO UPDATE SET sent=sent+1, last=excluded.last", (now.date().isoformat(), now.hour, f"{now:%H:%M}", f"{now:%H:%M}"))


async def stop(application):
    for c in list(CLIENTS.values()):
        await c.disconnect()  # aks holda to'xtashda Telethon xatolar to'kadi


async def logout(uid: int):
    """Telegram'dan chiqadi (sessiya Telegram'da ham yopiladi) va saqlangan sessiyani o'chiradi."""
    c = CLIENTS.pop(uid, None)
    ONLINE.pop(uid, None)
    try:
        if c is None and accounts.get_session(uid):
            c = new_client(accounts.get_session(uid))
            await c.connect()
        if c:
            await c.log_out()
    except Exception as e:
        log.warning("User %s: log_out bo'lmadi: %s", uid, e)
    accounts.drop_session(uid)


async def connect(uid: int, client: TelegramClient | None = None):
    """Userning klientini ishga tushiradi (sessiya bazadan yoki login'dan tayyor klient) va kuzatuvlarni ulaydi.
    UID shu userga o'rnatilgan kontekstda chaqiriladi."""
    if client is None:
        session = accounts.get_session(uid)
        if not session or not accounts.API_ID:
            return
        client = new_client(session)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            accounts.drop_session(uid)
            log.warning("User %s: Telegram sessiya bekor qilingan", uid)
            await agent.send(app.bot, uid, "⚠ Telegram sessiyangiz bekor qilingan. ⚙️ Sozlamalar → 📱 Telegram orqali qayta ulang.")
            return
    old = CLIENTS.get(uid)
    if old and old is not client:
        await old.disconnect()
    CLIENTS[uid] = client
    added = 0
    async for m in client.iter_messages(HUMO, limit=400):  # tarixni jimgina yuklab oladi
        added += bool(not m.out and save_tx(m.id, m.raw_text))
    client.add_event_handler(bound(uid, on_humo), events.NewMessage(chats=[HUMO], incoming=True))
    await client.get_dialogs(limit=600)  # guruh id'larini tanib olish uchun
    chats = sorted({chat for chat, _ in hw_sources()})
    if chats:
        await hw_backfill(chats)
        client.add_event_handler(bound(uid, on_study), events.NewMessage(chats=chats))
    client.add_event_handler(bound(uid, on_out), events.NewMessage(outgoing=True))
    assign.attach(uid, client)
    asyncio.create_task(insight.start(uid, client))  # tarixni yuklash uzoq: fon task'da
    log.info("User %s: Telethon ulandi, HUMO tarixidan %d ta yangi tranzaksiya", uid, added)


async def start(application):
    """Bot ishga tushganda: har userning saqlangan sessiyasi bilan ulanadi. Sessiya bo'lmasa o'sha user Telethon'siz."""
    global app
    app = application
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(send|cancel):"))
    await agent.for_users(connect)


import insight  # noqa: E402  (insight ham tg_user'ni import qiladi)
