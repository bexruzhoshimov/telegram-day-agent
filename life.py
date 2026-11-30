"""Hayot kundaligi: qayerda/nima qilgani (tur, joy, vaqt), o'zi haqidagi faktlar, kun bahosi va haftalik tartib."""
import json
import logging
import math
from datetime import date, datetime, timedelta

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

import agent

log = logging.getLogger("day-agent.life")
CATS = ["o'qish", "ish", "yo'l", "dam", "uyqu", "ovqat", "sport", "uy ishlari", "muloqot", "boshqa"]
NEAR_M = 250    # saqlangan joydan shuncha metr ichida bo'lsa — o'sha joy
PLACE_CATS = {"Uy": "dam", "Universitet": "o'qish", "Ish": "ish", "Ish 2": "ish"}
MAX_MIN = 180   # bitta yozuv eng ko'pi shuncha daqiqa deb hisoblanadi (keyingi yozuv bo'lmasa)

INSTRUCTION = f"""
- For every log action also fill: target = "<category>|<place>". category is one of: {', '.join(CATS)}.
  place = where the user is, short ("universitet", "ofis", "uy", "avtobus"), or empty if unknown. due_at = the time it
  happened when the user names one ("soat 3 da keldim"), otherwise "". One message describing several activities
  ("ertalab darsda bo'ldim, keyin ishga bordim") = several log actions, each with its own time if known.
- remember: the user states a lasting fact about themselves that will still be true next month: where the user works, lives or
  studies, their habits and routine, people around them, goals, preferences, health. text = the fact, one short
  Uzbek sentence. target = topic: ish, o'qish, odamlar, odatlar, maqsad, sog'liq, boshqa. Not for one-day events.
- analyze: the user asks how productive their day or week was, or asks for a weekly routine/schedule.
  text = "day" (rate today), "week" (build next week's routine). Leave reply empty.
- name_place: right after sending a location the user says what that place is ("bu sport zal", "bu do'stimning uyi").
  text = the place name, short. target = category of what the user does there."""

DAY_SCHEMA = {"type": "OBJECT", "required": ["score", "text"],
              "properties": {"score": {"type": "INTEGER"}, "text": {"type": "STRING"}}}


def init():
    with agent.db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS activity (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, cat TEXT, place TEXT, text TEXT);
            CREATE TABLE IF NOT EXISTS fact (id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, text TEXT UNIQUE, at TEXT);
            CREATE TABLE IF NOT EXISTS review (day TEXT PRIMARY KEY, score INTEGER, text TEXT);
            CREATE TABLE IF NOT EXISTS place (name TEXT PRIMARY KEY, lat REAL, lon REAL, cat TEXT);
            CREATE TABLE IF NOT EXISTS tg_stat (day TEXT, hour INTEGER, sent INTEGER, first TEXT, last TEXT, PRIMARY KEY (day, hour));
        """)
        if "mood" not in [c["name"] for c in conn.execute("PRAGMA table_info(review)")]:
            conn.execute("ALTER TABLE review ADD COLUMN mood INTEGER")
        if not conn.execute("SELECT 1 FROM activity LIMIT 1").fetchone():  # eski kundalik yozuvlarini ko'chirish
            conn.execute("INSERT INTO activity (at, cat, place, text) SELECT created_at, 'boshqa', '', text "
                         "FROM items WHERE kind='log' ORDER BY id")


def rows(since: date, until: date) -> list:
    with agent.db() as conn:
        return conn.execute("SELECT * FROM activity WHERE at>=? AND at<? ORDER BY at, id",
                            (since.isoformat(), (until + timedelta(days=1)).isoformat())).fetchall()


def minutes(acts: list) -> dict[str, int]:
    """Har yozuv keyingi yozuvgacha davom etgan deb hisoblanadi (shu kun ichida, eng ko'pi MAX_MIN)."""
    out: dict[str, int] = {}
    for a, b in zip(acts, list(acts[1:]) + [None]):
        start, sleep = datetime.fromisoformat(a["at"]), a["cat"] == "uyqu"   # uyqu ertasi kungi birinchi yozuvgacha
        gap = (datetime.fromisoformat(b["at"]) - start).total_seconds() / 60 if b and (sleep or b["at"][:10] == a["at"][:10]) else 60
        out[a["cat"]] = out.get(a["cat"], 0) + int(min(max(gap, 0), 720 if sleep else MAX_MIN))
    return out


def fmt_minutes(m: dict[str, int]) -> str:
    return ", ".join(f"{k} {v // 60}s {v % 60}d" for k, v in sorted(m.items(), key=lambda kv: -kv[1])) or "(yozuv yo'q)"


def fmt_acts(acts: list) -> str:
    return "\n".join(f"{a['at'][:16].replace('T', ' ')} [{a['cat']}]" + (f" @{a['place']}" if a["place"] else "")
                     + f" {a['text']}" for a in acts) or "(empty)"


def sleep_hours(day: date) -> float | None:
    """Shu kunga o'tar kechasi uyqusi: kecha 18:00 dan bugun 12:00 gacha boshlangan har "uyqu" yozuvidan keyingi yozuvgacha (yig'indi)."""
    with agent.db() as conn:
        acts = conn.execute("SELECT at, cat FROM activity WHERE at>=? AND at<? ORDER BY at, id",
                            (f"{day - timedelta(days=1)}T18:00", f"{day}T23:59")).fetchall()
    total = 0.0
    for a, b in zip(acts, acts[1:]):
        h = (datetime.fromisoformat(b["at"]) - datetime.fromisoformat(a["at"])).total_seconds() / 3600
        if a["cat"] == "uyqu" and b["cat"] != "uyqu" and a["at"] < f"{day}T12:00" and 0.5 <= h <= 14:
            total += h
    return round(total, 1) or None


def add_sleep(start: datetime, end: datetime) -> str:
    """Telegram'da kechasi offline bo'lgan oraliq = uyqu. Qo'lda yozilgan "yotdim"/"turdim" bo'lsa, ularga tegmaydi."""
    a, b = start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")
    with agent.db() as conn:
        manual = conn.execute("SELECT 1 FROM activity WHERE cat='uyqu' AND at>=? AND at<=?",
                              ((start - timedelta(hours=4)).isoformat(timespec="minutes"), b)).fetchone()
        awake = conn.execute("SELECT 1 FROM activity WHERE cat!='uyqu' AND at>? AND at<=?", (a, b)).fetchone()
    if awake:      # shu oraliqda o'zi nimadir yozgan: uxlamagan, shunchaki Telegram'ga kirmagan
        return ""
    if not manual:
        add_activity(start, "uyqu", "", "Uxladi (Telegram offline, avto)")
    add_activity(end, "boshqa", "", "Uyg'ondi (Telegram online, avto)")
    h = sleep_hours(end.date())
    return f"😴 Uyqu: {h} soat (Telegram'da {start:%H:%M} da offline, {end:%H:%M} da online)" if h else ""


def tg_text(day: date) -> str:
    """Telegram'dagi faollik (o'zi yozgan xabarlar): telefon qo'lda bo'lgan vaqtning bilvosita ko'rsatkichi."""
    with agent.db() as conn:
        st = conn.execute("SELECT * FROM tg_stat WHERE day=? ORDER BY hour", (day.isoformat(),)).fetchall()
    if not st:
        return "(no data)"
    return (f"{sum(r['sent'] for r in st)} messages sent, first {st[0]['first']}, last {st[-1]['last']}; by hour: "
            + ", ".join(f"{r['hour']:02d}h {r['sent']}" for r in st))


def facts() -> list:
    with agent.db() as conn:
        return conn.execute("SELECT * FROM fact ORDER BY id DESC LIMIT 60").fetchall()


def context_text() -> str:
    return "\n".join(f"- [{f['topic']}] {f['text']}" for f in facts()) or "(nothing yet)"


async def day_review(lessons: list[dict], day: date) -> str:
    acts = rows(day, day)
    if len(acts) < 2:
        return ("📊 Kunni baholash uchun yozuv kam. Kun davomida qayerda ekaningiz va nima qilayotganingizni "
                "ovozli yoki matn bilan tashlab turing.")
    mins = minutes(acts)
    with agent.db() as conn:
        spent = conn.execute("SELECT COALESCE(SUM(-amount),0) FROM tx WHERE amount<0 AND at LIKE ?", (f"{day}%",)).fetchone()[0]
    data = json.loads(await agent.gemini([{"text": f"""Rate how productive this day was for a university student.
Date: {day} ({agent.DAY_NAMES[day.weekday()]}). Their lessons that day:
{agent.fmt_lessons(agent.lessons_on(lessons, day))}
Their diary (time [category] @place text):
{fmt_acts(acts)}
Estimated minutes by category (each entry lasts until the next one): {fmt_minutes(mins)}
Open tasks: {agent.fmt_items(agent.open_items())}
Card spending that day: {spent:.0f} UZS. Sleep last night: {sleep_hours(day) or 'unknown'} hours.
Their own Telegram activity (messages the user sent): {tg_text(day)}
What is known about them:
{context_text()}
Return score (1-10) and text: Uzbek, plain text without markdown, at most 9 short lines: where the time went,
what was useful, what was wasted or missing (sleep, study, rest), and one concrete advice for tomorrow.
Judge only from the data; if the diary has gaps, say which hours are unknown instead of guessing. Be honest, not flattering."""}], DAY_SCHEMA))
    score = max(1, min(10, int(data.get("score") or 0)))
    with agent.db() as conn:
        conn.execute("INSERT INTO review (day, score, text) VALUES (?,?,?) ON CONFLICT(day) DO UPDATE SET score=excluded.score, "
                     "text=excluded.text", (day.isoformat(), score, data.get("text", "")))
    return f"📊 Kun bahosi: {score}/10\n⏱ {fmt_minutes(mins)}\n\n{data.get('text', '')}"


async def week_plan(lessons: list[dict], today: date) -> str:
    start = today + timedelta(days=(7 - today.weekday()) % 7 or 7) if today.weekday() >= 5 else today
    acts = rows(today - timedelta(days=14), today)
    with agent.db() as conn:
        scores = conn.execute("SELECT day, score FROM review ORDER BY day DESC LIMIT 14").fetchall()
    return f"🗓 Haftalik kun tartibi ({start:%d.%m} dan)\n\n" + await agent.gemini([{"text": f"""Build a realistic weekly routine in Uzbek for a university student,
for the 7 days starting {start} ({agent.DAY_NAMES[start.weekday()]}). Plain text, no markdown.
Fixed lessons:
{agent.fmt_week(lessons, start)}
Their real diary of the last 14 days (learn their usual wake-up, commute, work and sleep times and places from it):
{fmt_acts(acts)}
Minutes by category in those days: {fmt_minutes(minutes(acts))}
Day productivity scores: {', '.join(f"{s['day'][5:]}: {s['score']}" for s in scores) or '(none)'}
What is known about them:
{context_text()}
Open tasks and deadlines: {agent.fmt_items(agent.open_items())}
For each day give 5-8 lines "HH:MM-HH:MM what": wake-up, travel, lessons, work, homework/tasks before their deadline,
20-30 min of English/Russian practice (best on the commute), rest, sleep (at least 7 hours).
Follow their real habits where they work and fix what the scores and diary show is going wrong. If the diary is too
thin to know their habits, say so in one line at the top and use sensible defaults. End with 2 lines: main change this week and why."""}])


async def evening(bot, owner_id: int, lessons: list[dict], now: datetime):
    await bot.send_message(owner_id, "Bugun kayfiyat va energiya qanday bo'ldi?", reply_markup=InlineKeyboardMarkup([[
        InlineKeyboardButton(t, callback_data=f"mood:{now.date()}:{i}") for i, t in enumerate(("😫 1", "😕 2", "😐 3", "🙂 4", "🤩 5"), 1)]]))
    try:
        await agent.send(bot, owner_id, await day_review(lessons, now.date()))
        if now.weekday() == 6:
            await agent.send(bot, owner_id, await week_plan(lessons, now.date()))
    except Exception as e:
        log.exception("kun bahosi")
        await agent.send(bot, owner_id, f"⚠ Kun bahosi chiqmadi: {str(e)[:150]}")


async def handle_actions(result: dict, lessons: list[dict]) -> list[str]:
    out, now = [], agent.now_local()
    for act in result.get("actions") or []:
        kind, text = act.get("type"), (act.get("text") or "").strip()
        if kind == "log" and text and len(text) <= 300:
            cat, _, place = (act.get("target") or "").partition("|")
            try:
                at = datetime.fromisoformat(act.get("due_at") or "").replace(tzinfo=None)
            except ValueError:
                at = now.replace(tzinfo=None)
            with agent.db() as conn:
                conn.execute("INSERT INTO activity (at, cat, place, text) VALUES (?,?,?,?)",
                             (at.isoformat(timespec="minutes"), cat.strip() if cat.strip() in CATS else "boshqa", place.strip()[:40], text))
        elif kind == "remember" and text:
            with agent.db() as conn:
                conn.execute("INSERT OR IGNORE INTO fact (topic, text, at) VALUES (?,?,?)",
                             ((act.get("target") or "boshqa").strip()[:20], text, now.date().isoformat()))
            out.append(f"🧠 Eslab qoldim: {text}")
        elif kind == "name_place" and text:
            out.append(name_place(text[:40], (act.get("target") or "").strip()))
        elif kind == "analyze":
            out.append(await (week_plan(lessons, now.date()) if text == "week" else day_review(lessons, now.date())))
    return out


def sheet_tabs() -> dict[str, list]:
    """Google Sheets uchun: Kundalik (har yozuv), Kunlar (baho va vaqt taqsimoti), Men haqimda (faktlar)."""
    acts = rows(date(2020, 1, 1), agent.now_local().date())
    days: dict[str, list] = {}
    for a in acts:
        days.setdefault(a["at"][:10], []).append(a)
    with agent.db() as conn:
        reviews = {r["day"]: r for r in conn.execute("SELECT * FROM review")}
    return {
        "Kundalik": [["Sana", "Vaqt", "Tur", "Joy", "Nima"]] + [
            [a["at"][:10], a["at"][11:16], a["cat"], a["place"], a["text"]] for a in reversed(acts)],
        "Kunlar": [["Sana", "Baho", "Kayfiyat", "Uyqu (soat)", *[f"{c} (daq)" for c in CATS], "Xulosa"]] + [
            [d, (reviews[d]["score"] or "") if d in reviews else "", (reviews[d]["mood"] or "") if d in reviews else "",
             sleep_hours(date.fromisoformat(d)) or "", *[minutes(v).get(c, 0) for c in CATS],
             (reviews[d]["text"] or "") if d in reviews else ""] for d, v in sorted(days.items(), reverse=True)],
        "Men haqimda": [["Mavzu", "Fakt", "Sana"]] + [[f["topic"], f["text"], f["at"]] for f in facts()],
    }


# ---------- Lokatsiya ----------
def dist_m(a_lat, a_lon, b_lat, b_lon) -> float:
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b_lon - a_lon) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def nearest(lat: float, lon: float):
    with agent.db() as conn:
        places = conn.execute("SELECT * FROM place").fetchall()
    best = min(places, key=lambda p: dist_m(lat, lon, p["lat"], p["lon"]), default=None)
    return best if best and dist_m(lat, lon, best["lat"], best["lon"]) <= NEAR_M else None


async def address(lat: float, lon: float) -> str:
    """Koordinatadan manzil (OpenStreetMap Nominatim; faqat koordinata yuboriladi)."""
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": "day-agent/1.0"}) as client:
            d = (await client.get("https://nominatim.openstreetmap.org/reverse", params={
                "format": "jsonv2", "lat": lat, "lon": lon, "zoom": 18, "accept-language": "uz"})).json()
        a = d.get("address", {})
        parts = [d.get("name"), a.get("road"), a.get("suburb") or a.get("city_district"), a.get("city") or a.get("town")]
        return ", ".join(dict.fromkeys(p for p in parts if p))[:80] or f"{lat:.4f}, {lon:.4f}"
    except Exception:
        return f"{lat:.4f}, {lon:.4f}"


def name_place(name: str, cat: str = "") -> str:
    """Oxirgi yuborilgan (noma'lum) nuqtaga nom beradi: keyingi safar o'zi taniydi."""
    last = json.loads(agent.get_meta("loc_last") or "{}")
    if not last.get("act"):
        return "⚠ Avval lokatsiya yuboring, keyin joy nomini ayting."
    cat = PLACE_CATS.get(name) or (cat if cat in CATS else "boshqa")
    with agent.db() as conn:
        conn.execute("INSERT OR REPLACE INTO place (name, lat, lon, cat) VALUES (?,?,?,?)", (name, last["lat"], last["lon"], cat))
        conn.execute("UPDATE activity SET place=?, cat=?, text=? WHERE id=?", (name, cat, f"{name}da", last["act"]))
    agent.set_meta("loc_last", json.dumps({**last, "name": name, "act": 0}, ensure_ascii=False))
    return f"📍 Saqlandi: {name} ({cat}). Keyingi safar bu joyni o'zim taniyman."


async def on_location(update, context):
    msg = update.effective_message
    if not agent.is_owner(update) or not msg or not msg.location:
        return
    lat, lon, now = msg.location.latitude, msg.location.longitude, agent.now_local().replace(tzinfo=None)
    live = bool(msg.location.live_period)   # jonli lokatsiya: har yangilanishda keladi, faqat joy o'zgarsa yoziladi
    last, place = json.loads(agent.get_meta("loc_last") or "{}"), nearest(lat, lon)
    name = place["name"] if place else (msg.venue.title if msg.venue else "")
    if live and (name == last.get("name") or (not place and last.get("name") == "")):
        return
    trip = ""
    if last.get("at"):
        km = dist_m(lat, lon, last["lat"], last["lon"]) / 1000
        mins = (now - datetime.fromisoformat(last["at"])).total_seconds() / 60
        if km >= 0.3 and mins < 600:
            trip = f"\n🛣 Oldingi nuqta: {last.get('name') or last.get('addr') or '?'} — {km:.1f} km, {mins:.0f} daqiqa oldin"
    addr = "" if place else await address(lat, lon)
    cat = place["cat"] if place else ("yo'l" if live else "boshqa")
    text = f"{name}da" if place else (f"Yo'lda: {addr}" if live else f"{name or addr}")
    with agent.db() as conn:
        act = conn.execute("INSERT INTO activity (at, cat, place, text) VALUES (?,?,?,?)",
                           (now.isoformat(timespec="minutes"), cat, (name or addr)[:40], text)).lastrowid
    agent.set_meta("loc_last", json.dumps({"lat": lat, "lon": lon, "at": now.isoformat(timespec="minutes"),
                                           "name": name if place else "", "addr": addr, "act": 0 if place else act}, ensure_ascii=False))
    if place:
        today = [a for a in rows(now.date(), now.date()) if a["place"] == name]
        await agent.send(context.bot, msg.chat_id, f"📍 {name} ({cat}) — kundalikka yozildi. Bugun bu yerda {len(today)}-marta.{trip}")
    elif not live:
        buttons = [InlineKeyboardButton(n, callback_data=f"loc:{n}") for n in PLACE_CATS]
        await context.bot.send_message(msg.chat_id, f"📍 {name or addr}{trip}\n\nBu qayer? Tugmani bosing yoki nomini yozing "
                                       "(\"bu sport zal\") — keyingi safar o'zim taniyman.",
                                       reply_markup=InlineKeyboardMarkup([buttons]))


async def on_place_button(update, context):
    q = update.callback_query
    await q.answer()
    if agent.is_owner(update):
        await q.edit_message_text(name_place(q.data.split(":", 1)[1]))


# ---------- Tez belgilash, kayfiyat, avto-yozuv, statistika ----------
QUICK = ["📚 O'qish", "💼 Ish", "🚌 Yo'l", "😌 Dam", "🛏 Uyqu", "🍽 Ovqat", "🏃 Sport", "🧹 Uy ishlari", "👥 Muloqot"]  # CATS tartibida
ASK_GAP_MIN = 90   # shuncha daqiqa yozuv bo'lmasa so'raydi (08:00–23:00, dars paytida emas)


def add_activity(at: datetime, cat: str, place: str, text: str):
    with agent.db() as conn:
        conn.execute("INSERT INTO activity (at, cat, place, text) VALUES (?,?,?,?)",
                     (at.replace(tzinfo=None).isoformat(timespec="minutes"), cat, place, text))


def recent_place(now: datetime, mins: int = 45) -> str | None:
    """Oxirgi lokatsiya yangi bo'lsa — joy nomi (noma'lum joy bo'lsa manzil); eski bo'lsa None."""
    last = json.loads(agent.get_meta("loc_last") or "{}")
    if not last.get("at") or (now.replace(tzinfo=None) - datetime.fromisoformat(last["at"])).total_seconds() > mins * 60:
        return None
    return last.get("name") or last.get("addr") or ""


async def on_quick(update, context):
    q = update.callback_query
    await q.answer()
    if not agent.is_owner(update):
        return
    kind, _, val = q.data.partition(":")
    if kind == "mood":
        day, n = val.rsplit(":", 1)
        with agent.db() as conn:
            conn.execute("INSERT INTO review (day, mood) VALUES (?,?) ON CONFLICT(day) DO UPDATE SET mood=excluded.mood", (day, int(n)))
        return await q.edit_message_text(f"Kayfiyat: {n}/5 — yozildi.")
    now, cat = agent.now_local(), CATS[int(val)]
    add_activity(now, cat, recent_place(now) or "", QUICK[int(val)].split(" ", 1)[1])
    await q.edit_message_text(f"✓ {now:%H:%M} — {cat}. Tafsiloti bo'lsa yozing yoki ovozli ayting.")


async def tick(context, now: datetime, owner_id: int, in_lesson: bool):
    lessons, today = agent.lessons(), now.date().isoformat()
    with agent.db() as conn:
        last = conn.execute("SELECT at, cat FROM activity ORDER BY at DESC LIMIT 1").fetchone()
    for l in agent.lessons_on(lessons, now.date()):   # dars vaqtida o'zi yozmagan bo'lsa — avtomatik "darsda"
        key = f"{today}T{l['start']}"
        if l["start"] <= f"{now:%H:%M}" < l["end"] and agent.get_meta("auto_lesson") != key:
            agent.set_meta("auto_lesson", key)
            if (not last or last["at"] < key) and recent_place(now) in (None, "Universitet"):
                add_activity(datetime.fromisoformat(key), "o'qish", "Universitet", f"Darsda: {l['subject']} (avto)")
            return
    asked = agent.get_meta("checkin_at") or ""
    quiet = max(last["at"] if last else "", asked)
    asleep = last and last["cat"] == "uyqu" and now.hour < 10
    if 8 <= now.hour < 23 and not in_lesson and not asleep and (
            not quiet or (now.replace(tzinfo=None) - datetime.fromisoformat(quiet)).total_seconds() >= ASK_GAP_MIN * 60):
        agent.set_meta("checkin_at", now.replace(tzinfo=None).isoformat(timespec="minutes"))
        rows_ = [[InlineKeyboardButton(t, callback_data=f"act:{i}") for i, t in enumerate(QUICK)][k:k + 3] for k in range(0, 9, 3)]
        await context.bot.send_message(owner_id, "📍 Hozir nima qilyapsiz? Tugmani bosing, yoki yozing / ovoz / lokatsiya tashlang.",
                                       reply_markup=InlineKeyboardMarkup(rows_))


def stats(days: int = 7) -> str:
    """Oxirgi kunlar: baho, kayfiyat, uyqu va vaqt taqsimoti (AI'siz, faqat hisob)."""
    today, total, lines = agent.now_local().date(), {}, []
    with agent.db() as conn:
        reviews = {r["day"]: r for r in conn.execute("SELECT * FROM review")}
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        m, r, sl = minutes(rows(d, d)), reviews.get(d.isoformat()), sleep_hours(d)
        for k, v in m.items():
            total[k] = total.get(k, 0) + v
        top = ", ".join(f"{k} {v / 60:.1f}s" for k, v in sorted(m.items(), key=lambda kv: -kv[1])[:3]) or "yozuv yo'q"
        lines.append(f"{agent.DAY_NAMES[d.weekday()][:3]} {d:%d.%m} | baho {r['score'] if r and r['score'] else '–'} | "
                     f"kayfiyat {r['mood'] if r and r['mood'] else '–'} | uyqu {sl or '–'} | {top}")
    return f"📈 Oxirgi {days} kun\n\n" + "\n".join(lines) + f"\n\n⏱ Jami: {fmt_minutes(total)}"


async def stats_cmd(update, context):
    if agent.is_owner(update):
        await agent.send(context.bot, update.effective_chat.id, stats())


agent.INITS.append(init)


def register(app):
    app.add_handler(MessageHandler(filters.LOCATION | filters.VENUE, on_location))
    app.add_handler(CallbackQueryHandler(on_place_button, pattern=r"^loc:"))
    app.add_handler(CallbackQueryHandler(on_quick, pattern=r"^(act|mood):"))
    app.add_handler(CommandHandler("stats", stats_cmd))
