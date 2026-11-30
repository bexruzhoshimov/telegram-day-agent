"""Telegram akkauntga bot ichida kirish: raqam (kontakt) → Telegram kodi tugmalar bilan → kerak bo'lsa 2FA parol.
Kod oddiy xabar bilan yuborilsa Telegram uni "boshqaga ulashildi" deb bekor qiladi, shuning uchun inline klaviatura."""
import asyncio
import logging
import time

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, ContextTypes
from telethon.errors import (FloodWaitError, PasswordHashInvalidError, PhoneCodeExpiredError, PhoneCodeInvalidError,
                             PhoneNumberBannedError, PhoneNumberInvalidError, SessionPasswordNeededError)
from telethon.utils import get_display_name

import accounts
import agent
import tg_user

log = logging.getLogger("day-agent.tglogin")
PENDING: dict[int, dict] = {}  # uid -> {client, phone, hash, code, step: code|password, at}
TTL = 600  # 10 daqiqada tugatilmagan login bekor qilinadi


def keypad() -> Kb:
    rows = [[Btn(d, callback_data=f"tgl:d:{d}") for d in ds] for ds in ("123", "456", "789")]
    rows.append([Btn("⌫", callback_data="tgl:del"), Btn("0", callback_data="tgl:d:0"), Btn("✅ Kirish", callback_data="tgl:ok")])
    rows.append([Btn("🔄 Kodni qayta yuborish", callback_data="tgl:resend"), Btn("✖️ Bekor", callback_data="tgl:cancel")])
    return Kb(rows)


def code_text(code: str, note: str = "") -> str:
    return (f"{note}🔐 Telegram'dan (\"Telegram\" rasmiy chatiga) kelgan kodni pastdagi tugmalar bilan kiriting.\n"
            f"Kodni xabar qilib yozmang — Telegram uni bekor qiladi.\n\nKod: {' '.join(code) if code else '—'}")


async def show(q, text: str, kb: Kb | None = None):
    try:
        await q.edit_message_text(text, reply_markup=kb)
    except BadRequest as e:  # "Message is not modified": o'sha tugma qayta bosildi
        if "not modified" not in str(e):
            raise


async def drop(uid: int):
    p = PENDING.pop(uid, None)
    if p:
        await p["client"].disconnect()


async def cleanup():
    for uid, p in list(PENDING.items()):
        if time.time() - p["at"] > TTL:
            await drop(uid)


async def begin(bot, uid: int, phone: str):
    """Kod so'raydi va klaviaturani yuboradi."""
    await drop(uid)
    client = tg_user.new_client()
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except FloodWaitError as e:
        await client.disconnect()
        return await bot.send_message(uid, f"⏳ Telegram urinishlarni vaqtincha chekladi: {e.seconds // 60 + 1} daqiqadan keyin qayta urinib ko'ring.")
    except (PhoneNumberInvalidError, PhoneNumberBannedError):
        await client.disconnect()
        return await bot.send_message(uid, "⚠ Bu raqam bilan Telegram'ga kirib bo'lmaydi.")
    except Exception:
        await client.disconnect()
        raise
    PENDING[uid] = {"client": client, "phone": phone, "hash": sent.phone_code_hash, "code": "", "step": "code",
                    "at": time.time()}
    await bot.send_message(uid, code_text(""), reply_markup=keypad())


async def finish(bot, uid: int, q=None):
    p = PENDING.pop(uid)
    client = p["client"]
    accounts.save_session(uid, client.session.save())
    me = await client.get_me()
    text = (f"✅ Telegram ulandi: {get_display_name(me)}.\n\nEndi HUMO, guruhlardagi vazifalar va sizga berilgan "
            "topshiriqlarni kuzataman. Yozishmalaringizni tahlil qilib, bir ozdan keyin statistika yuboraman.")
    if q:
        await show(q, text)
    else:
        await bot.send_message(uid, text)

    async def attach():  # alohida task: uzoq yuklash (tarix) login javobini ushlab turmasin
        agent.set_user(uid)
        try:
            await tg_user.connect(uid, client)
        except Exception:
            log.exception("User %s: Telethon ulanmadi", uid)
    asyncio.create_task(attach())


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q, uid = update.callback_query, update.effective_user.id
    _, action, *rest = q.data.split(":")
    if action == "start":
        await q.answer()
        row = accounts.user(uid)
        if not row or not row["phone"]:
            return await context.bot.send_message(uid, accounts.CONSENT, reply_markup=accounts.contact_kb())
        await show(q, "📲 Kod yuborilmoqda...")
        return await begin(context.bot, uid, row["phone"])
    p = PENDING.get(uid)
    if not p:
        await q.answer()
        return await show(q, "⌛ Login eskirgan. ⚙️ Sozlamalar → 📱 Telegram orqali qaytadan boshlang.")
    await q.answer()
    if action == "d" and len(p["code"]) < 6:
        p["code"] += rest[0]
    elif action == "del":
        p["code"] = p["code"][:-1]
    elif action == "cancel":
        await drop(uid)
        return await show(q, "✖️ Bekor qilindi. Keyinroq: ⚙️ Sozlamalar → 📱 Telegram.")
    elif action == "resend":
        await show(q, "🔄 Yangi kod yuborilmoqda...")
        return await begin(context.bot, uid, p["phone"])
    elif action == "ok" and p["step"] == "code":
        try:
            await p["client"].sign_in(p["phone"], p["code"], phone_code_hash=p["hash"])
        except SessionPasswordNeededError:
            p["step"] = "password"
            return await show(q, "🔑 Akkauntda ikki bosqichli himoya bor. Bulutli parolni (2FA) shu chatga xabar qilib "
                                 "yuboring — xabaringiz darhol o'chiriladi.")
        except PhoneCodeInvalidError:
            p["code"] = ""
            return await show(q, code_text("", "❌ Kod noto'g'ri, qaytadan kiriting.\n\n"), keypad())
        except PhoneCodeExpiredError:
            p["code"] = ""
            return await show(q, code_text("", "⌛ Kod eskirgan — 🔄 Kodni qayta yuborish tugmasini bosing.\n\n"), keypad())
        return await finish(context.bot, uid, q)
    if p["step"] == "code":
        await show(q, code_text(p["code"]), keypad())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Login davomidagi matn: 2FA parol (darhol o'chiriladi) yoki xato yozilgan kod. Ishlatilgan bo'lsa True."""
    msg, uid = update.effective_message, update.effective_user.id
    p = PENDING.get(uid)
    if not p or not msg.text:
        return False
    try:
        await msg.delete()  # parol yoki kod chatda qolmasin
    except Exception:
        pass
    if p["step"] == "code":
        await msg.chat.send_message("⚠ Kodni xabar qilib yozmang — Telegram uni bekor qiladi. Yuqoridagi tugmalardan "
                                    "foydalaning (kod bekor bo'lgan bo'lsa 🔄 Kodni qayta yuborish).")
        return True
    try:
        await p["client"].sign_in(password=msg.text)
    except PasswordHashInvalidError:
        await msg.chat.send_message("❌ Parol noto'g'ri, qayta yuboring.")
        return True
    await finish(context.bot, uid)
    return True


def register(app):
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^tgl:"))
