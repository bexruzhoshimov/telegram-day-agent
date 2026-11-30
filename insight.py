"""Telegram yozishmalar tahlili (user roziligi bilan, CONSENT matnida aytilgan):
- shaxsiy chatlardagi xabarlar: vaqt va yo'nalish; matn faqat userning o'zi yozganlaridan (suhbatdoshniki saqlanmaydi);
- dashboard (PNG): qaysi kun/soatda yozadi, kim bilan ko'p yozishadi, kunlik xabarlar, javob berish tezligi;
- yozish uslubi profili: bot javoblarini userning o'z uslubida yozadi."""
import asyncio
import io
import json
import logging
import random
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, filters
from telethon import events
from telethon.tl.types import User
from telethon.utils import get_display_name

import agent
import gemini

log = logging.getLogger("day-agent.insight")
DASH_BTN = "📊 Dashboard"
BACKFILL_DAYS, BACKFILL_CHATS, PER_CHAT = 90, 60, 1500
STYLE_MIN = 40          # uslubni o'rganish uchun kamida shuncha o'z xabari
DASH_HOUR = 20          # yakshanba shu soatda haftalik dashboard
WEEK = ["Du", "Se", "Ch", "Pa", "Ju", "Sh", "Ya"]
# dataviz palitrasi: 1-slot ko'k (siz), 2-slot to'q sariq (ular); ketma-ket shkala — bitta ko'k
BLUE, ORANGE, INK, INK2, GRID = "#257de0", "#f47230", "#191919", "#666666", "#e6e6e6"
RAMP = ["#ffffff", "#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]

STYLE_PROMPT = """Below are {n} Telegram messages the user wrote to friends, family and colleagues, one per line.
1. profile: describe the user's personal texting style so another writer can imitate it: language and script (Uzbek
Latin/Cyrillic, Russian, mixing), formality, typical greetings, slang and favourite words, emoji and punctuation habits,
capitalization, message length, humour. Concrete and short, max 120 words, in English.
2. examples: copy 12 short messages from the list that show the style best.
3. summary_uz: 2-3 sentences in Uzbek Latin script telling the user how they write, friendly, no judging.

Messages:
{msgs}"""
STYLE_SCHEMA = {"type": "OBJECT", "properties": {
    "profile": {"type": "STRING"}, "examples": {"type": "ARRAY", "items": {"type": "STRING"}},
    "summary_uz": {"type": "STRING"}}, "required": ["profile", "examples", "summary_uz"]}


def init():
    with agent.db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS pm (chat_id INTEGER, msg_id INTEGER, at TEXT, out INTEGER, text TEXT,
                PRIMARY KEY (chat_id, msg_id));
            CREATE TABLE IF NOT EXISTS peer (chat_id INTEGER PRIMARY KEY, name TEXT);
        """)


agent.INITS.append(init)


# ---------- yig'ish ----------
def person(e) -> bool:
    return isinstance(e, User) and not (e.bot or e.is_self or e.deleted or e.support or e.id == 777000)


def save(msgs: list, chat_id: int, name: str):
    rows = [(chat_id, m.id, m.date.astimezone(agent.TZ).replace(tzinfo=None).isoformat(timespec="minutes"), int(m.out),
             ((m.raw_text or "").strip() or None) if m.out else None) for m in msgs if not m.action]
    with agent.db() as conn:
        conn.executemany("INSERT OR IGNORE INTO pm (chat_id, msg_id, at, out, text) VALUES (?,?,?,?,?)", rows)
        conn.execute("INSERT OR REPLACE INTO peer (chat_id, name) VALUES (?, ?)", (chat_id, name))


async def backfill(client) -> int:
    """Oxirgi 90 kundagi shaxsiy chatlar (eng faol 60 tasi)."""
    cutoff, chats, n = datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS), 0, 0
    async for d in client.iter_dialogs(limit=300):
        if not person(d.entity) or not d.message or d.message.date < cutoff:
            continue
        msgs = []
        async for m in client.iter_messages(d.entity, limit=PER_CHAT):
            if m.date < cutoff:
                break
            msgs.append(m)
        save(msgs, d.id, get_display_name(d.entity))
        chats, n = chats + 1, n + len(msgs)
        if chats >= BACKFILL_CHATS:
            break
    return n


async def on_pm(event):
    chat = await event.get_chat()
    if person(chat):
        save([event.message], event.chat_id, get_display_name(chat))


async def start(uid: int, client):
    """Telegram ulanganda (alohida task): kuzatuvni ulaydi; birinchi marta tarixni yuklab, tahlilni yuboradi."""
    agent.set_user(uid)
    client.add_event_handler(tg_user.bound(uid, on_pm), events.NewMessage(func=lambda e: e.is_private))
    if agent.get_meta("pm_backfill"):
        return
    try:
        n = await backfill(client)
        agent.set_meta("pm_backfill", agent.now_local().isoformat(timespec="minutes"))
        log.info("User %s: %d ta xabar yuklandi", uid, n)
        await send_dashboard(tg_user.app.bot, uid)
        style = await build_style()
        if style:
            await agent.send(tg_user.app.bot, uid, f"🗣 Yozish uslubingiz\n\n{style['summary_uz']}\n\nEndi javoblarimni "
                                                   "shu uslubda yozaman (⚙️ Sozlamalar → 🔔 da o'chirsa bo'ladi).")
    except Exception:
        log.exception("User %s: yozishmalar tahlili", uid)


# ---------- dashboard ----------
def stats(days: int = 30) -> dict:
    since = (agent.now_local() - timedelta(days=days)).isoformat(timespec="minutes")
    with agent.db() as conn:
        rows = conn.execute("SELECT chat_id, at, out FROM pm WHERE at>=? ORDER BY chat_id, at", (since,)).fetchall()
        names = {r["chat_id"]: r["name"] for r in conn.execute("SELECT chat_id, name FROM peer")}
    heat = [[0] * 24 for _ in range(7)]
    sent, got, daily, replies, waiting = Counter(), Counter(), Counter(), [], {}
    for r in rows:
        t, chat = datetime.fromisoformat(r["at"]), r["chat_id"]
        if r["out"]:
            heat[t.weekday()][t.hour] += 1
            sent[chat] += 1
            daily[t.date()] += 1
            if chat in waiting:  # suhbatdosh yozgandan keyin birinchi javob
                gap = (t - waiting.pop(chat)).total_seconds() / 60
                if gap <= 720:
                    replies.append(gap)
        else:
            got[chat] += 1
            waiting.setdefault(chat, t)
    top = [(names.get(c, str(c)), sent[c], got[c]) for c, _ in (sent + got).most_common(10)]
    replies.sort()
    return {"days": days, "heat": heat, "top": top, "daily": daily, "sent": sum(sent.values()),
            "got": sum(got.values()), "reply_min": replies[len(replies) // 2] if replies else None}


def top_peers(n: int = 20) -> list[tuple[int, str]]:
    """Eng ko'p yozishilgan odamlar (oxirgi 30 kun): [(id, ism)]."""
    since = (agent.now_local() - timedelta(days=30)).isoformat(timespec="minutes")
    with agent.db() as conn:
        return [(r["chat_id"], r["name"]) for r in conn.execute(
            "SELECT p.chat_id, peer.name FROM pm p JOIN peer USING (chat_id) WHERE p.at>=? GROUP BY p.chat_id "
            "ORDER BY COUNT(*) DESC LIMIT ?", (since, n))]


def clean(name: str) -> str:
    """Grafik shriftida yo'q belgilar (emoji) olib tashlanadi."""
    name = re.sub(r"[^\u0000-⿿]", "", name or "").strip()
    return (name[:22] + "…") if len(name) > 23 else name or "?"


def render(st: dict) -> bytes:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "text.color": INK, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": GRID})
    fig = plt.figure(figsize=(9, 11.5), dpi=120, facecolor="white")
    gs = fig.add_gridspec(3, 1, height_ratios=[1.05, 1.35, 0.9], hspace=0.5)

    ax = fig.add_subplot(gs[0])
    im = ax.imshow(st["heat"], aspect="auto", cmap=LinearSegmentedColormap.from_list("seq", RAMP), interpolation="nearest")
    bar = fig.colorbar(im, ax=ax, fraction=0.03, pad=0.015)
    bar.set_label("xabarlar soni", color=INK2)
    bar.outline.set_visible(False)
    bar.ax.tick_params(length=0)
    ax.set_yticks(range(7), WEEK)
    ax.set_xticks(range(0, 24, 2), [f"{h:02d}" for h in range(0, 24, 2)])
    ax.set_title("Qaysi kun va soatda yozasiz (siz yuborgan xabarlar)", loc="left", fontsize=12, color=INK)
    ax.tick_params(length=0)
    for side in ax.spines.values():
        side.set_visible(False)

    ax = fig.add_subplot(gs[1])
    top = st["top"][::-1]
    names = [clean(n) for n, _, _ in top]
    ax.barh(names, [s for _, s, _ in top], color=BLUE, height=0.6, edgecolor="white", linewidth=2, label="Siz yozgan")
    ax.barh(names, [g for _, _, g in top], left=[s for _, s, _ in top], color=ORANGE, height=0.6, edgecolor="white",
            linewidth=2, label="Sizga yozilgan")
    for i, (_, s, g) in enumerate(top):
        ax.text(s + g, i, f"  {s + g}", va="center", fontsize=9, color=INK2)
    ax.set_title("Kim bilan ko'p yozishasiz", loc="left", fontsize=12, color=INK)
    ax.legend(loc="lower right", frameon=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(length=0)
    for k in ("top", "right", "left"):
        ax.spines[k].set_visible(False)

    ax = fig.add_subplot(gs[2])
    today = agent.now_local().date()
    days = [today - timedelta(days=i) for i in range(st["days"] - 1, -1, -1)]
    ax.bar(range(len(days)), [st["daily"].get(d, 0) for d in days], color=BLUE, width=0.75)
    ax.set_xticks(range(0, len(days), 5), [f"{d:%d.%m}" for d in days[::5]])
    ax.set_title("Har kuni nechta xabar yozdingiz", loc="left", fontsize=12, color=INK)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(length=0)
    for k in ("top", "right", "left"):
        ax.spines[k].set_visible(False)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


def caption(st: dict) -> str:
    flat = [(st["heat"][d][h], d, h) for d in range(7) for h in range(24)]
    hours = [sum(st["heat"][d][h] for d in range(7)) for h in range(24)]
    peak_h = max(range(24), key=lambda h: hours[h])
    _, peak_d, peak_dh = max(flat)
    lines = [f"📊 Telegram faolligingiz (oxirgi {st['days']} kun)",
             f"✍️ Siz yozgan: {st['sent']} ta (kuniga ~{st['sent'] // st['days']}), sizga yozilgan: {st['got']} ta",
             f"⏰ Eng faol soatingiz: {peak_h:02d}:00–{peak_h + 1:02d}:00; eng qizg'in payt: {WEEK[peak_d]} {peak_dh:02d}:00"]
    if st["top"]:
        lines.append("👥 Ko'p yozishasiz: " + ", ".join(clean(n) for n, _, _ in st["top"][:3]))
    if st["reply_min"] is not None:
        m = st["reply_min"]
        lines.append(f"⚡ Odatda javob berasiz: {m:.0f} daqiqada" if m < 90 else f"⚡ Odatda javob berasiz: {m / 60:.1f} soatda")
    return "\n".join(lines)


async def send_dashboard(bot, uid: int):
    st = stats()
    if not st["sent"] and not st["got"]:
        return await bot.send_message(uid, "📊 Hali ma'lumot yo'q: Telegram akkauntingizni ulang (⚙️ Sozlamalar → 📱 Telegram).")
    png = await asyncio.to_thread(render, st)
    await bot.send_photo(uid, png, caption=caption(st))


async def dashboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_dashboard(context.bot, update.effective_user.id)


# ---------- yozish uslubi ----------
async def build_style() -> dict | None:
    with agent.db() as conn:
        texts = [r["text"] for r in conn.execute(
            "SELECT text FROM pm WHERE out=1 AND text IS NOT NULL AND length(text) BETWEEN 8 AND 300 ORDER BY at DESC LIMIT 2000")]
    if len(texts) < STYLE_MIN:
        return None
    sample = random.sample(texts, min(400, len(texts)))
    res = json.loads(await gemini.gemini([{"text": STYLE_PROMPT.format(
        n=len(sample), msgs="\n".join(t.replace("\n", " ") for t in sample))}], STYLE_SCHEMA))
    res = {"profile": res["profile"], "examples": res["examples"][:12], "summary_uz": res["summary_uz"],
           "at": agent.now_local().date().isoformat(), "n": len(texts)}
    agent.set_meta("style", json.dumps(res, ensure_ascii=False))
    return res


def style_text() -> str:
    """AI ko'rsatmasiga: "reply" ni userning o'z uslubida yozish."""
    st = json.loads(agent.get_meta("style") or "{}")
    if not st or not agent.on("style"):
        return ""
    return ("\n\nWrite \"reply\" the way the user texts their friends: mirror their style (script, slang, emoji, length, "
            f"punctuation) while staying helpful and clear. Their style: {st['profile']}\n"
            f"Their typical messages: {' | '.join(st['examples'][:8])}")


async def tick(context, now: datetime, owner_id: int, in_lesson: bool):
    if not tg_user.cl() or not agent.get_meta("pm_backfill"):
        return
    week = f"{now:%G-%V}"
    if now.weekday() == 6 and now.hour >= DASH_HOUR and agent.get_meta("dash_week") != week:
        agent.set_meta("dash_week", week)
        await send_dashboard(context.bot, owner_id)
        st = json.loads(agent.get_meta("style") or "{}")
        if not st.get("at") or st["at"] <= (now.date() - timedelta(days=7)).isoformat():
            await build_style()  # yangi xabarlar bilan uslub yangilanadi


def register(app):
    app.add_handler(CommandHandler("dashboard", dashboard_cmd))
    app.add_handler(MessageHandler(filters.Regex(f"^{DASH_BTN}$"), dashboard_cmd))


import tg_user  # noqa: E402
