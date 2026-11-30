"""Admin: yangi userlarni tasdiqlash, /admin panel (userlar, xatolar, xabar tarqatish, AI limit),
xatolar haqida batafsil xabar (har ERROR log: bazaga, adminga — bir xil xato soatiga bir marta)."""
import asyncio
import hashlib
import logging
import os
import re
import time
import traceback
from datetime import timedelta

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import accounts
import agent

log = logging.getLogger("day-agent.admin")
BOT = None  # setup() da: log handler xabar yuborishi uchun
RESEND = 3600
STATUS = {"active": "🟢", "pending": "🟡", "blocked": "⛔"}


async def notify(bot, text: str, kb: Kb | None = None):
    for a in accounts.ADMIN_IDS:
        try:
            await bot.send_message(a, text[:4000], reply_markup=kb)
        except Exception as e:  # warning: ERROR bo'lsa log handler yana shu yerga keladi
            log.warning("adminga yuborilmadi: %s", e)


async def notify_new(bot, u, phone: str):
    await notify(bot, f"🆕 Yangi user so'rovi\n\n👤 {u.full_name}" + (f" @{u.username}" if u.username else "") +
                 f"\n🆔 {u.id}\n📱 +{phone.lstrip('+')}",
                 Kb([[Btn("✅ Tasdiqlash", callback_data=f"adm:ok:{u.id}"), Btn("⛔ Rad etish", callback_data=f"adm:no:{u.id}")]]))


# ---------- xatolar ----------
def redact(text: str) -> str:
    for secret in (agent.BOT_TOKEN, os.environ.get("SECRET_KEY", ""), os.environ.get("TG_API_HASH", "")):
        if secret:
            text = text.replace(secret, "***")
    for rx in gemini.KEY_RES.values():
        text = rx.sub("***", text)
    return text


class AdminLog(logging.Handler):
    def emit(self, record):
        try:
            tb = redact("".join(traceback.format_exception(*record.exc_info))) if record.exc_info else ""
            last = tb.strip().splitlines()[-1] if tb else record.msg if isinstance(record.msg, str) else ""
            sig = hashlib.sha1(f"{record.name}:{record.lineno}:{last.split(':')[0]}".encode()).hexdigest()[:16]
            text, uid, now = redact(record.getMessage())[:500], agent.UID.get(None), accounts.now()
            place = f"{record.name} — {record.funcName}:{record.lineno}"
            with accounts.gdb() as c:
                row = c.execute("SELECT id, sent_at, n FROM errors WHERE sig=?", (sig,)).fetchone()
                if row:
                    c.execute("UPDATE errors SET n=n+1, last_at=?, uid=?, text=?, tb=? WHERE id=?", (now, uid, text, tb, row["id"]))
                    eid, n = row["id"], row["n"] + 1
                else:
                    eid, n = c.execute("INSERT INTO errors (sig, at, last_at, uid, place, text, tb) VALUES (?,?,?,?,?,?,?)",
                                       (sig, now, now, uid, place, text, tb)).lastrowid, 1
                send = BOT and (not row or not row["sent_at"] or time.time() - float(row["sent_at"]) > RESEND)
                if send:
                    c.execute("UPDATE errors SET sent_at=? WHERE id=?", (str(time.time()), eid))
            if send:
                who = accounts.user(uid) if uid else None
                msg = (f"🚨 Xato #{eid}" + (f" ({n}-marta)" if n > 1 else "") + f"\n📍 {place}\n👤 " +
                       (f"{who['name']} ({uid})" if who else str(uid or "—")) + f"\n🕓 {now}\n💬 {text}\n\n{tb[-3000:]}")
                asyncio.get_running_loop().create_task(notify(BOT, msg))
        except RuntimeError:
            pass  # event loop yo'q (masalan to'xtash paytida): xato bazada qoldi
        except Exception:
            self.handleError(record)


def setup(app):
    global BOT
    BOT = app.bot
    logging.getLogger().addHandler(AdminLog(level=logging.ERROR))


# ---------- panel ----------
def panel() -> tuple[str, Kb]:
    with accounts.gdb() as c:
        st = dict(c.execute("SELECT status, COUNT(*) FROM users GROUP BY status").fetchall())
        ai = dict(c.execute("SELECT src, SUM(n) FROM ai_usage WHERE day=? GROUP BY src",
                            (agent.now_local().date().isoformat(),)).fetchall())
        errs = c.execute("SELECT COUNT(*) FROM errors WHERE last_at>=?",
                         ((agent.now_local() - timedelta(days=1)).isoformat(timespec="minutes"),)).fetchone()[0]
    text = (f"🛠 Admin panel\n\n👥 Userlar: {st.get('active', 0)} faol, {st.get('pending', 0)} kutmoqda, "
            f"{st.get('blocked', 0)} bloklangan\n🤖 Bugun AI: o'z kalitlari {ai.get('own', 0)}, admin kaliti {ai.get('admin', 0)} "
            f"(limit {accounts.ai_limit()}/user)\n🔌 Telegram ulangan: {len(tg_user.CLIENTS)}\n⚠️ Xatolar (24 soat): {errs}")
    return text, Kb([[Btn("👥 Userlar", callback_data="adm:users"), Btn("⚠️ Xatolar", callback_data="adm:errs")],
                     [Btn("📢 Xabar tarqatish", callback_data="adm:bc"), Btn(f"🔢 AI limit: {accounts.ai_limit()}", callback_data="adm:lim")],
                     [Btn("🔄 Yangilash", callback_data="adm:home")]])


def user_view(uid: int) -> tuple[str, Kb]:
    u = accounts.user(uid)
    if not u:
        return "User topilmadi.", Kb([[Btn("⬅️ Orqaga", callback_data="adm:users")]])
    keys = ", ".join(f"{accounts.AI_NAMES[p].split()[0]} {len(accounts.secrets(uid, p))}" for p in accounts.AI_NAMES)
    tg = "ulangan" if accounts.get_session(uid) else "yo'q"
    text = (f"{STATUS.get(u['status'], '')} {u['name']}" + (f" @{u['username']}" if u["username"] else "") +
            f"\n🆔 {uid}\n📱 {('+' + u['phone'].lstrip('+')) if u['phone'] else '—'}\n📅 {u['created_at']}\n"
            f"🔌 Telegram: {tg}\n🔑 {keys}\n"
            f"🤖 Bugun: o'z {accounts.used_ai(uid, 'own')}, admin {accounts.used_ai(uid)}")
    toggle = Btn("⛔ Bloklash", callback_data=f"adm:no:{uid}") if u["status"] == "active" else \
        Btn("✅ Faollashtirish", callback_data=f"adm:ok:{uid}")
    return text, Kb([[toggle, Btn("🗑 O'chirish", callback_data=f"adm:del:{uid}")],
                     [Btn("⬅️ Orqaga", callback_data="adm:users")]])


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if accounts.is_admin():
        text, kb = panel()
        await update.message.reply_text(text, reply_markup=kb)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not accounts.is_admin():
        return await q.answer()
    await q.answer()
    _, action, *rest = q.data.split(":")
    back = Kb([[Btn("⬅️ Orqaga", callback_data="adm:home")]])
    if action == "home":
        context.user_data.pop("await", None)
        await q.edit_message_text(*panel()[:1], reply_markup=panel()[1])
    elif action == "users":
        with accounts.gdb() as c:
            rows = c.execute("SELECT id, name, status FROM users ORDER BY status='active', created_at DESC LIMIT 40").fetchall()
        kb = [[Btn(f"{STATUS.get(r['status'], '')} {r['name'] or r['id']}", callback_data=f"adm:u:{r['id']}")] for r in rows]
        await q.edit_message_text(f"👥 Userlar ({len(rows)})", reply_markup=Kb(kb + back.inline_keyboard))
    elif action == "u":
        await q.edit_message_text(*user_view(int(rest[0]))[:1], reply_markup=user_view(int(rest[0]))[1])
    elif action in ("ok", "no"):
        uid = int(rest[0])
        was = (accounts.user(uid) or {"status": ""})["status"]
        accounts.set_status(uid, "active" if action == "ok" else "blocked")
        if action == "ok" and was != "active":
            await context.bot.send_message(uid, "✅ Admin so'rovingizni tasdiqladi!")
            await asyncio.create_task(accounts.welcome(context.bot, uid))  # task: UID admin kontekstiga aralashmasin
        elif action == "no" and was != "blocked":
            await context.bot.send_message(uid, "⛔ Botdan foydalanish ruxsati berilmadi.")
        await q.edit_message_text(*user_view(uid)[:1], reply_markup=user_view(uid)[1])
    elif action == "del":
        uid = int(rest[0])
        if rest[1:] != ["yes"]:
            return await q.edit_message_text(f"🗑 {uid} ning hamma ma'lumoti o'chiriladi. Ishonchingiz komilmi?", reply_markup=Kb(
                [[Btn("✅ Ha", callback_data=f"adm:del:{uid}:yes"), Btn("⬅️ Yo'q", callback_data=f"adm:u:{uid}")]]))
        await accounts.wipe(uid)
        await q.edit_message_text(f"🗑 {uid} o'chirildi.", reply_markup=back)
    elif action == "errs":
        with accounts.gdb() as c:
            rows = c.execute("SELECT id, last_at, n, place, text FROM errors ORDER BY last_at DESC LIMIT 12").fetchall()
        kb = [[Btn(f"#{r['id']} ×{r['n']} {r['last_at'][5:]} {r['text'][:30]}", callback_data=f"adm:e:{r['id']}")] for r in rows]
        await q.edit_message_text("⚠️ Oxirgi xatolar" if rows else "⚠️ Xato yo'q 🎉", reply_markup=Kb(kb + back.inline_keyboard))
    elif action == "e":
        with accounts.gdb() as c:
            r = c.execute("SELECT * FROM errors WHERE id=?", (int(rest[0]),)).fetchone()
        if r:
            await agent.send(context.bot, q.message.chat_id, f"🚨 Xato #{r['id']} (×{r['n']}, birinchi {r['at']}, oxirgi {r['last_at']})\n"
                                                             f"📍 {r['place']}\n👤 {r['uid']}\n💬 {r['text']}\n\n{r['tb'] or ''}")
    elif action == "bc":
        context.user_data["await"] = "adm:bc"
        await q.edit_message_text("📢 Hamma faol userlarga yuboriladigan xabarni yozing:", reply_markup=back)
    elif action == "lim":
        context.user_data["await"] = "adm:lim"
        await q.edit_message_text(f"🔢 Admin kaliti bilan har userga kunlik AI so'rovlar soni (hozir {accounts.ai_limit()}). "
                                  "Yangi sonni yuboring:", reply_markup=back)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    waiting, msg = context.user_data.get("await") or "", update.effective_message
    if not waiting.startswith("adm:") or not accounts.is_admin():
        return False
    context.user_data.pop("await")
    if waiting == "adm:lim":
        if not (msg.text or "").strip().isdigit():
            await msg.reply_text("⚠ Faqat son yuboring.")
            return True
        accounts.set_setting("ai_limit", int(msg.text.strip()))
        await msg.reply_text(f"✓ Limit: {accounts.ai_limit()} ta/kun")
    elif waiting == "adm:bc":
        ok = 0
        for uid in accounts.active_ids():
            try:
                await context.bot.send_message(uid, f"📢 {msg.text}")
                ok += 1
            except Exception as e:
                log.warning("broadcast %s: %s", uid, e)
            await asyncio.sleep(0.05)  # Telegram limiti: soniyasiga ~30 xabar
        await msg.reply_text(f"✓ {ok} ta userga yuborildi")
    return True


def register(app):
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^adm:"))


import gemini  # noqa: E402
import tg_user  # noqa: E402
