"""Avtomatik xabarlar: ertalabki brifing, ob-havo, dars oldi eslatma (Gemini'siz) va yakshanba haftalik sarhisob."""
import logging
from datetime import date, datetime, timedelta

import httpx

import agent
import finance
import google_api

log = logging.getLogger("day-agent.daily")
BRIEF_HOUR = 7          # ertalabki brifing (Mac uxlab qolsa, 12:00 gacha uyg'onganda yuboradi)
LESSON_WARN_MIN = 10    # darsdan necha daqiqa oldin eslatadi
WEATHER_URL = ("https://api.open-meteo.com/v1/forecast?latitude=41.31&longitude=69.28&timezone=Asia%2FTashkent"
               "&forecast_days=2&current=temperature_2m,precipitation"
               "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max")


MONTHS = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]

INSTRUCTION = """
- lessons: the user asks about their lessons or timetable for a day ("bugun darslarim", "ertaga dars bormi", "juma kuni
  nechida boshlanadi"). due_at = that date (today if not said). For the whole week add one action per day that
  has lessons. Leave reply empty: the bot prints the timetable itself."""


def lessons_card(lessons: list[dict], d: date) -> str:
    """Bir kunlik dars jadvali — o'qishga qulay kartochka."""
    today, day = agent.now_local().date(), agent.lessons_on(lessons, d)
    title = "☀️ BUGUNGI" if d == today else "🌙 ERTANGI" if d == today + timedelta(days=1) else "📚"
    out = [f"{title} DARSLAR\n🗓 {agent.DAY_NAMES[d.weekday()]}, {d.day}-{MONTHS[d.month - 1]}"]
    for i, l in enumerate(day, 1):
        out.append(f"{i}. {l['subject']}\n🕘 {l['start']} – {l['end']} · 🚪 {l['room']}"
                   + (f"\n👨‍🏫 {l['teacher']}" if l.get("teacher") else "")
                   + (f"\n👥 Birga: {', '.join(g.split(' (')[0] for g in l['with'])}" if l.get("with") else ""))
    out.append(f"📋 Jami {len(day)} ta dars" if day else "🎉 Dars yo'q")
    return "\n\n".join(out)


def handle_actions(result: dict, lessons: list[dict]) -> list[str]:
    out = []
    for act in result.get("actions") or []:
        if act.get("type") == "lessons":
            try:
                d = date.fromisoformat((act.get("due_at") or "")[:10])
            except ValueError:
                d = agent.now_local().date()
            out.append(lessons_card(lessons, d))
    return out


async def refresh_weather() -> str:
    """Toshkent ob-havosini meta'ga yozadi (soatiga bir marta); AI kontekstida ham shu matn ishlatiladi."""
    async with httpx.AsyncClient(timeout=20) as client:
        d = (await client.get(WEATHER_URL)).json()
    day, parts = d["daily"], []
    for i, label in enumerate(("bugun", "ertaga")):
        lo, hi, rain = day["temperature_2m_min"][i], day["temperature_2m_max"][i], day["precipitation_probability_max"][i]
        hint = "soyabon oling" if (rain or 0) >= 50 else "qalin kiyining" if hi < 5 else "kurtka kerak" if hi < 15 or lo < 6 else "yengil kiyim yetadi"
        parts.append(f"{label} {lo:.0f}…{hi:.0f}°, yog'in ehtimoli {rain or 0}% — {hint}")
    text = f"Toshkent: hozir {d['current']['temperature_2m']:.0f}°; " + "; ".join(parts)
    agent.set_meta("weather", text)
    return text


def brief(lessons: list[dict], now: datetime) -> str:
    today = now.date()
    due = [r for r in agent.open_items() if r["due_at"] and r["due_at"][:10] <= today.isoformat()]
    with agent.db() as conn:
        unlabeled = conn.execute("SELECT COUNT(*) FROM tx WHERE note IS NULL AND at>=?",
                                 ((today.replace(day=1)).isoformat(),)).fetchone()[0]
    events = google_api.events_on(today)
    money = ""
    if finance.balance() is not None:
        money = f"\n\n💳 Qoldiq: {finance.money(finance.balance())} UZS\n{finance.safe_to_spend()}"
        money += f"\nBu oy izohsiz {unlabeled} ta amaliyot" if unlabeled else ""
        money += f"\n\n🤝 Qarzlar:\n{finance.debts_text()}" if finance.debts() else ""
    return (f"☀️ Xayrli tong! {agent.DAY_NAMES[today.weekday()]}, {today:%d.%m}\n\n"
            f"🌤 {agent.get_meta('weather') or 'ob-havo olinmadi'}\n\n"
            f"{lessons_card(lessons, today)}\n\n"
            + (f"📆 Uchrashuvlar:\n{events}\n\n" if events else "") +
            f"📌 Bugungi va muddati o'tgan:\n{agent.fmt_items(due)}{money}")


async def weekly_review(now: datetime) -> str:
    since = (now - timedelta(days=7)).isoformat(timespec="minutes")
    with agent.db() as conn:
        diary = conn.execute("SELECT created_at, text FROM items WHERE kind='log' AND created_at>=? ORDER BY id", (since,)).fetchall()
        tasks = conn.execute("SELECT text, done, due_at FROM items WHERE kind='task' AND (created_at>=? OR done=0)", (since,)).fetchall()
        spend = conn.execute("SELECT COALESCE(note, merchant) k, SUM(-amount) s FROM tx WHERE amount<0 AND at>=? AND "
                             "COALESCE(note,'') NOT LIKE 'o''z o''tkazma%' GROUP BY k ORDER BY s DESC LIMIT 10", (since,)).fetchall()
    return await agent.gemini([{"text": f"""Write a weekly review in Uzbek for a university student. Plain text, no markdown, max 15 lines.
Sections: what got done, where the time went, spending, what slipped, 3 priorities for next week. Be concrete and honest.
Diary: {'; '.join(f"{r['created_at'][5:16]} {r['text']}" for r in diary) or '(empty)'}
Tasks: {'; '.join(('DONE ' if r['done'] else 'OPEN ') + r['text'][:80] for r in tasks) or '(none)'}
Spending (UZS): {'; '.join(f"{r['k']}: {r['s']:.0f}" for r in spend) or '(none)'}"""}])


async def tick(context, now: datetime, owner_id: int):
    lessons, today = agent.lessons(), now.date().isoformat()
    if agent.get_meta("weather_at") != f"{today}-{now.hour}":
        agent.set_meta("weather_at", f"{today}-{now.hour}")
        try:
            await refresh_weather()
        except Exception as e:
            log.warning("ob-havo olinmadi: %s", e)
    if BRIEF_HOUR <= now.hour < 12 and agent.get_meta("brief") != today:
        agent.set_meta("brief", today)
        await agent.send(context.bot, owner_id, brief(lessons, now))
    week = f"{now:%G-%V}"
    if now.weekday() == 6 and now.hour >= 19 and agent.get_meta("weekly") != week:
        agent.set_meta("weekly", week)
        await agent.send(context.bot, owner_id, "🗓 Haftalik sarhisob\n\n" + await weekly_review(now))
    for l in agent.lessons_on(lessons, now.date()):
        left = (datetime.fromisoformat(f"{today}T{l['start']}") - now).total_seconds() / 60
        if 0 < left <= LESSON_WARN_MIN and agent.get_meta("lesson_warn") != f"{today}T{l['start']}":
            agent.set_meta("lesson_warn", f"{today}T{l['start']}")
            await agent.send(context.bot, owner_id, f"🔔 {left:.0f} daqiqadan keyin: {l['subject']}, {l['room']}-xona "
                                                    f"({l['start']}–{l['end']})")
