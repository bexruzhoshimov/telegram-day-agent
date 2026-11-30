"""Til o'rganish (ingliz, rus): bo'sh paytda mini-dars, kartochka bilan takrorlash, kunlik eslatma."""
import json
import logging
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler

import agent

log = logging.getLogger("day-agent.learn")
LANGS = {"en": ("🇬🇧", "English", "B1 intermediate"), "ru": ("🇷🇺", "Russian", "A2-B1 pre-intermediate")}
STEPS = [1, 3, 7, 14, 30]   # to'g'ri javobdan keyin necha kunda qayta so'raladi (har safar keyingi pog'ona)
NEW_PER_LANG = 4
TIP_HOUR = 12               # kunlik eslatma (tushlik payti, dars vaqtida emas)

INSTRUCTION = """
- learn: the user has free time or is on the way ("avtobusdaman", "yo'ldaman", "bo'shman", "navbatda turibman"), or the user asks
  to learn or practise English or Russian. text = "en", "ru", or "" for both. When the user also says where the user is or
  what the user is doing, add a log action too."""

SCHEMA = {"type": "OBJECT", "required": ["items"], "properties": {"items": {"type": "ARRAY", "items": {
    "type": "OBJECT", "required": ["lang", "word", "translation", "example", "example_uz"],
    "properties": {k: {"type": "STRING"} for k in ("lang", "word", "translation", "example", "example_uz")}}}}}


def init():
    with agent.db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS vocab (
            id INTEGER PRIMARY KEY AUTOINCREMENT, lang TEXT, word TEXT, translation TEXT, example TEXT,
            level INTEGER DEFAULT 0, due TEXT, added TEXT, UNIQUE(lang, word))""")


def due_cards(langs: list[str]) -> list:
    marks = ",".join("?" * len(langs))
    with agent.db() as conn:
        return conn.execute(f"SELECT * FROM vocab WHERE lang IN ({marks}) AND due<=? ORDER BY due, id",
                            (*langs, agent.now_local().date().isoformat())).fetchall()


async def new_words(langs: list[str]) -> str:
    """AI'dan yangi so'z/iboralar oladi, bazaga yozadi (ertadan takrorlanadi) va dars matnini qaytaradi."""
    with agent.db() as conn:
        known = [r["word"] for r in conn.execute("SELECT word FROM vocab ORDER BY id DESC LIMIT 300")]
    spec = "; ".join(f'{NEW_PER_LANG} for lang "{l}" ({LANGS[l][1]}, level {LANGS[l][2]})' for l in langs)
    data = json.loads(await agent.gemini([{"text": f"""You teach languages to an Uzbek university student.
Give new vocabulary: {spec}. Choose useful everyday words, collocations and short phrases for study, work,
IT and daily life that the user probably does not know yet; no rare or bookish words. Not from this list: {', '.join(known) or '-'}.
For each item: lang ("en" or "ru"), word (in the target language), translation (Uzbek, Latin script),
example (one natural sentence in the target language), example_uz (its Uzbek translation)."""}], SCHEMA))
    today, lines = agent.now_local().date(), []
    with agent.db() as conn:
        for it in data.get("items", []):
            if it.get("lang") not in langs or not it.get("word"):
                continue
            new = conn.execute("INSERT OR IGNORE INTO vocab (lang, word, translation, example, due, added) VALUES (?,?,?,?,?,?)",
                               (it["lang"], it["word"].strip(), it["translation"].strip(),
                                f"{it['example']} — {it['example_uz']}", (today + timedelta(days=1)).isoformat(),
                                today.isoformat())).rowcount
            if new:
                lines.append(f"{LANGS[it['lang']][0]} {it['word']} — {it['translation']}\n    {it['example']}\n    {it['example_uz']}")
    return ("🎓 Yangi so'zlar (ertadan takrorlashga chiqadi):\n\n" + "\n\n".join(lines)) if lines else "⚠ Yangi so'z olinmadi"


async def send_card(bot, chat_id: int, langs: list[str]) -> bool:
    cards = due_cards(langs)
    if not cards:
        return False
    c, tag = cards[0], ",".join(langs)
    await bot.send_message(chat_id, f"{LANGS[c['lang']][0]} {c['word']}\n\nTarjimasini eslaysizmi? (qolgan: {len(cards)})",
                           reply_markup=InlineKeyboardMarkup([[
                               InlineKeyboardButton("✅ Bilaman", callback_data=f"voc:{c['id']}:1:{tag}"),
                               InlineKeyboardButton("❌ Bilmayman", callback_data=f"voc:{c['id']}:0:{tag}")]]))
    return True


async def session(bot, chat_id: int, langs: list[str]):
    """Avval muddati kelgan so'zlarni takrorlatadi; takrorlash bo'lmasa yangi so'z beradi."""
    if not await send_card(bot, chat_id, langs):
        await agent.send(bot, chat_id, await new_words(langs))


async def on_card(update, context):
    q = update.callback_query
    await q.answer()
    if not agent.is_owner(update):
        return
    _, cid, ok, tag = q.data.split(":")
    with agent.db() as conn:
        c = conn.execute("SELECT * FROM vocab WHERE id=?", (cid,)).fetchone()
        if not c:
            return await q.edit_message_text("Bu kartochka topilmadi.")
        level = min(c["level"] + 1, len(STEPS)) if ok == "1" else 0
        days = STEPS[level - 1] if level else 1
        conn.execute("UPDATE vocab SET level=?, due=? WHERE id=?",
                     (level, (agent.now_local().date() + timedelta(days=days)).isoformat(), cid))
    await q.edit_message_text(f"{LANGS[c['lang']][0]} {c['word']} — {c['translation']}\n{c['example']}\n\n"
                              f"{'✅' if ok == '1' else '❌'} keyingi takror: {days} kundan keyin")
    langs = tag.split(",")
    if not await send_card(context.bot, update.effective_chat.id, langs):
        buttons = [InlineKeyboardButton(f"{LANGS[l][0]} Yangi so'zlar", callback_data=f"new:{l}") for l in langs]
        await context.bot.send_message(update.effective_chat.id, "👏 Bugungi takrorlash tugadi.",
                                       reply_markup=InlineKeyboardMarkup([buttons]))


async def on_new(update, context):
    q = update.callback_query
    await q.answer()
    if agent.is_owner(update):
        await q.edit_message_reply_markup(None)
        try:
            await agent.send(context.bot, update.effective_chat.id, await new_words([q.data.split(":")[1]]))
        except Exception as e:
            await agent.send(context.bot, update.effective_chat.id, f"⚠ {str(e)[:200]}")


async def learn_cmd(update, context):
    if agent.is_owner(update):
        try:
            await session(context.bot, update.effective_chat.id, list(LANGS))
        except Exception as e:
            await agent.send(context.bot, update.effective_chat.id, f"⚠ {str(e)[:200]}")


async def handle_actions(result: dict, context, chat_id: int) -> list[str]:
    for act in result.get("actions") or []:
        if act.get("type") == "learn":
            lang = (act.get("text") or "").strip().lower()
            await session(context.bot, chat_id, [lang] if lang in LANGS else list(LANGS))
    return []


async def tick(context, now, owner_id: int, in_lesson: bool):
    """Kuniga bir marta: takrorlash kerak bo'lsa eslatadi, so'z umuman bo'lmasa birinchi to'plamni beradi."""
    if now.hour != TIP_HOUR or in_lesson or agent.get_meta("learn_tip") == now.date().isoformat():
        return
    agent.set_meta("learn_tip", now.date().isoformat())
    due = due_cards(list(LANGS))
    if due:
        await agent.send(context.bot, owner_id, f"🎓 Bugun {len(due)} ta so'z takrorlash kerak. "
                                                "Bo'sh qolganda \"bo'shman\" deb yozing yoki /learn")
    else:
        await agent.send(context.bot, owner_id, await new_words(list(LANGS)))


agent.INITS.append(init)


def register(app):
    app.add_handler(CommandHandler("learn", learn_cmd))
    app.add_handler(CallbackQueryHandler(on_card, pattern=r"^voc:"))
    app.add_handler(CallbackQueryHandler(on_new, pattern=r"^new:"))
