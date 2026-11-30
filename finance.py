"""Shaxsiy moliya: kategoriya, byudjet va ogohlantirish, kunlik xavfsiz sarf, naqd xarajat, qarzlar daftari, hisobot."""
import re
import time
from calendar import monthrange

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler

import agent

CATS = ["ovqat", "transport", "aloqa", "o'qish", "kiyim", "ko'ngilochar", "sog'liq", "uy", "qarz", "boshqa"]
OWN = "o'z o'tkazma"          # o'z kartalar aro aylanma: kirim ham, chiqim ham emas
LOW_BALANCE = 50_000          # qoldiq shundan kamaysa ogohlantiradi
GENERIC = re.compile(r"P2P|PEREVOD|DEPOSIT|VISA DIRECT|HUM2HUM", re.I)  # bu joylar kimga ketganini bildirmaydi
DEBT_SIGN = {"berdim": 1, "oldim": -1, "qaytardi": -1, "qaytardim": 1}  # musbat qoldiq = menga qarzdor

INSTRUCTION = """
Money (card transactions arrive from the bank bot automatically; amounts are in UZS, "20 ming" = 20000):
- tx_note: the user explains a card transaction (answer to "Bu pul qayerga ketdi / qayerdan tushdi?"). item_id = tx id from
  "Unlabelled card transactions" (the most recent one unless the user says otherwise), text = short label ("tushlik",
  "taksi", "oylik"), target = category, exactly one of: {cats}; for income use "kirim". If it was a
  transfer between their own cards or accounts, text and target must both be exactly "o'z o'tkazma".
- cash: money that did not go through the card ("naqd 20 ming taksiga berdim"). item_id = amount (positive),
  text = label, target = category from the list, or "kirim" if the user received it.
- debt: lending and borrowing. target = the other person's name in base form, item_id = amount (positive),
  text = exactly one of "berdim" (the user lent to that person), "oldim" (the user borrowed from that person), "qaytardi"
  (that person paid them back), "qaytardim" (the user paid that person back). due_at = promised return date if said.
  If a card transaction is that same money, also add tx_note for it with target "qarz".
- set_budget: the user sets a monthly spending limit. target = category from the list, or "jami" for all spending.
  item_id = limit (0 removes it).
- finance_report: the user asks about their money, spending, income, budget, debts or a report. text = month YYYY-MM
  (current month if not said).""".replace("{cats}", ", ".join(CATS))


def money(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ")


def init():
    with agent.db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tx (id INTEGER PRIMARY KEY, at TEXT, amount REAL, kind TEXT,
                                           merchant TEXT, balance REAL, note TEXT, cat TEXT);
            CREATE TABLE IF NOT EXISTS budget (cat TEXT PRIMARY KEY, amount REAL);
            CREATE TABLE IF NOT EXISTS debt (id INTEGER PRIMARY KEY AUTOINCREMENT, person TEXT, amount REAL,
                                             kind TEXT, at TEXT, due_at TEXT);
        """)
        if "cat" not in [c["name"] for c in conn.execute("PRAGMA table_info(tx)")]:
            conn.execute("ALTER TABLE tx ADD COLUMN cat TEXT")


def balance() -> float | None:
    with agent.db() as conn:
        row = conn.execute("SELECT balance FROM tx WHERE balance IS NOT NULL ORDER BY at DESC LIMIT 1").fetchone()
    return row["balance"] if row else None


def spent(month: str, cat: str | None = None) -> float:
    with agent.db() as conn:
        return conn.execute("SELECT COALESCE(SUM(-amount), 0) FROM tx WHERE amount<0 AND at LIKE ? "
                            "AND COALESCE(cat,'')!=? AND (? IS NULL OR cat=?)", (month + "%", OWN, cat, cat)).fetchone()[0]


def safe_to_spend() -> str:
    """Oy oxirigacha kuniga qancha sarflasa bo'ladi: qoldiq va (bo'lsa) umumiy byudjetdan kichigi."""
    today, bal = agent.now_local().date(), balance()
    if bal is None:
        return ""
    days = monthrange(today.year, today.month)[1] - today.day + 1
    with agent.db() as conn:
        total = conn.execute("SELECT amount FROM budget WHERE cat='jami'").fetchone()
    left = min(bal, total["amount"] - spent(f"{today:%Y-%m}")) if total else bal
    return f"Kunlik xavfsiz sarf: ~{money(max(left, 0) / days)} UZS (oy oxirigacha {days} kun)"


def budget_alerts(cat: str | None) -> list[str]:
    month, out = f"{agent.now_local():%Y-%m}", []
    with agent.db() as conn:
        limits = {r["cat"]: r["amount"] for r in conn.execute("SELECT * FROM budget")}
    for c in {cat, "jami"} & set(limits):
        used = spent(month, None if c == "jami" else c)
        level = 100 if used >= limits[c] else 80 if used >= limits[c] * 0.8 else 0
        if level and not agent.get_meta(f"budget:{month}:{c}:{level}"):
            agent.set_meta(f"budget:{month}:{c}:{level}", "1")
            out.append(f"{'🚨' if level == 100 else '⚠'} Byudjet «{c}»: {used / limits[c] * 100:.0f}% "
                       f"({money(used)} / {money(limits[c])} UZS)")
    return out


def on_new_tx(tx: dict) -> str:
    """Yangi karta amaliyoti uchun xabar: tanish joy bo'lsa o'zi kategoriyalaydi, bo'lmasa so'raydi."""
    lines = [f"{'💸' if tx['amount'] < 0 else '💰'} {money(tx['amount'])} UZS — {tx['merchant']} ({tx['at'][11:]})",
             f"Qoldiq: {money(tx['balance'])} UZS"]
    known = None
    if tx["amount"] < 0 and not GENERIC.search(tx["merchant"]):
        with agent.db() as conn:  # shu joy kamida 2 marta bir xil kategoriyaga yozilganmi
            cats = conn.execute("SELECT cat, COUNT(*) n FROM tx WHERE merchant=? AND cat IS NOT NULL GROUP BY cat",
                                (tx["merchant"],)).fetchall()
            if len(cats) == 1 and cats[0]["n"] >= 2:
                known = conn.execute("SELECT note, cat FROM tx WHERE merchant=? AND cat=? ORDER BY at DESC LIMIT 1",
                                     (tx["merchant"], cats[0]["cat"])).fetchone()
                conn.execute("UPDATE tx SET note=?, cat=? WHERE id=?", (known["note"], known["cat"], tx["id"]))
    if known:
        lines.append(f"→ {known['note']} ({known['cat']}), avtomatik. Noto'g'ri bo'lsa ayting.")
        lines += budget_alerts(known["cat"])
    else:
        lines.append("Bu pul qayerga ketdi?" if tx["amount"] < 0 else "Bu pul qayerdan tushdi?")
    today = f"{agent.now_local():%Y-%m-%d}"
    if tx["balance"] < LOW_BALANCE and agent.get_meta("low_balance") != today:
        agent.set_meta("low_balance", today)
        lines.append(f"⚠ Qoldiq kam: {money(tx['balance'])} UZS")
    return "\n".join(lines)


# ---------- Qarzlar ----------
def debts() -> list[tuple[str, float, str | None]]:
    """(kim, qoldiq, muddat): musbat = u menga qarzdor, manfiy = men unga qarzdorman."""
    with agent.db() as conn:
        rows = conn.execute("SELECT person, SUM(amount) s, MAX(due_at) due FROM debt GROUP BY person "
                            "HAVING ABS(s) >= 1 ORDER BY ABS(s) DESC").fetchall()
    return [(r["person"], r["s"], r["due"]) for r in rows]


def debts_text() -> str:
    today = f"{agent.now_local():%Y-%m-%d}"
    return "\n".join(
        (f"{p} sizga {money(s)} UZS qaytarishi kerak" if s > 0 else f"Siz {p}ga {money(-s)} UZS qaytarishingiz kerak")
        + (f" (muddat {due[:10]}{', oʻtib ketgan' if due[:10] < today else ''})" if due else "")
        for p, s, due in debts())


def add_debt(person: str, amount: float, kind: str, due: str | None) -> str:
    if kind not in DEBT_SIGN or amount <= 0 or not person:
        return "⚠ Qarz: kim, qancha va berdingizmi/oldingizmi — aniq ayting"
    person = person.strip().title()
    with agent.db() as conn:
        conn.execute("INSERT INTO debt (person, amount, kind, at, due_at) VALUES (?,?,?,?,?)",
                     (person, amount * DEBT_SIGN[kind], kind, agent.now_local().isoformat(timespec="minutes"), due or None))
    left = next((s for p, s, _ in debts() if p == person), 0)
    did = {"berdim": "siz qarz berdingiz", "oldim": "siz qarz oldingiz",
           "qaytardi": "u qaytardi", "qaytardim": "siz qaytardingiz"}[kind]
    state = "hisob yopildi ✓" if not left else (f"endi u sizga {money(left)} UZS qaytarishi kerak" if left > 0
                                               else f"endi siz unga {money(-left)} UZS qaytarishingiz kerak")
    return f"🤝 {person}: {did} — {money(amount)} UZS\n{state}"


# ---------- Hisobot ----------
def report(month: str) -> str:
    with agent.db() as conn:
        rows = conn.execute("SELECT * FROM tx WHERE at LIKE ? ORDER BY at", (month + "%",)).fetchall()
        limits = {r["cat"]: r["amount"] for r in conn.execute("SELECT * FROM budget")}
    if not rows:
        return f"💳 {month}: amaliyot yo'q"
    own = [r for r in rows if (r["cat"] or r["note"] or "").lower().startswith(OWN)]
    rows = [r for r in rows if r not in own]
    income, expense = [r for r in rows if r["amount"] > 0], [r for r in rows if r["amount"] < 0]
    total_in, total_out = sum(r["amount"] for r in income), -sum(r["amount"] for r in expense)

    def grouped(part, key):
        groups: dict[str, float] = {}
        for r in part:
            groups[key(r)] = groups.get(key(r), 0) + abs(r["amount"])
        return sorted(groups.items(), key=lambda kv: -kv[1])

    lines = [f"💳 Hisobot {month} ({len(rows)} ta amaliyot)", f"\nKirim: {money(total_in)} UZS"]
    lines += [f"  {money(v):>12}  {k}" for k, v in grouped(income, lambda r: r["note"] or r["merchant"])[:5]]
    lines.append(f"\nChiqim: {money(total_out)} UZS" + (f" (limit {money(limits['jami'])})" if "jami" in limits else ""))
    for k, v in grouped(expense, lambda r: r["cat"] or "izohsiz"):
        limit = f"  — limitning {v / limits[k] * 100:.0f}%" if limits.get(k) else ""
        lines.append(f"  {money(v):>12}  {k}{limit}")
    if total_in:
        lines.append(f"\nTejaldi: {money(total_in - total_out)} UZS ({(total_in - total_out) / total_in * 100:.0f}%)")
    if own:
        lines.append(f"O'z kartalar aro: {money(sum(abs(r['amount']) for r in own) / 2)} UZS (hisobga kirmaydi)")
    if debts():
        lines.append("\nQarzlar:\n" + debts_text())
    if month == f"{agent.now_local():%Y-%m}" and balance() is not None:
        lines.append(f"\nQoldiq: {money(balance())} UZS\n{safe_to_spend()}")
    unlabeled = sum(1 for r in rows if not r["note"])
    if unlabeled:
        lines.append(f"Izohsiz: {unlabeled} ta — izoh bersangiz kategoriyalar aniqlashadi")
    if agent.get_meta("sheet_id"):
        lines.append(f"\nTo'liq jadval: https://docs.google.com/spreadsheets/d/{agent.get_meta('sheet_id')}")
    return "\n".join(lines)


# ---------- Izohsizlarni tugma bilan saralash (/sort) ----------
SORT_OPTS = [OWN, "kirim"] + CATS + ["har xil"]


def sort_prompt():
    """Eng katta izohsiz guruh (bitta joy) uchun savol va tugmalar; izohsiz qolmagan bo'lsa None."""
    with agent.db() as conn:
        g = conn.execute("SELECT merchant, MIN(id) k, COUNT(*) n, SUM(MAX(amount, 0)) i, SUM(MAX(-amount, 0)) o "
                         "FROM tx WHERE note IS NULL GROUP BY merchant ORDER BY SUM(ABS(amount)) DESC LIMIT 1").fetchone()
        left = conn.execute("SELECT COUNT(*) FROM tx WHERE note IS NULL").fetchone()[0]
    if not g:
        return None
    buttons = [InlineKeyboardButton(o, callback_data=f"fin:{g['k']}:{i}") for i, o in enumerate(SORT_OPTS)]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton("⏹ To'xtatish", callback_data="fin:0:0")])
    return (f"🗂 {g['merchant']}\n{g['n']} ta izohsiz amaliyot: kirim {money(g['i'])}, chiqim {money(g['o'])} UZS\n"
            f"Bularning hammasi nima edi? (jami izohsiz: {left} ta)", InlineKeyboardMarkup(rows))


async def sort_cmd(update, context):
    if agent.is_owner(update):
        prompt = sort_prompt()
        if prompt:
            await context.bot.send_message(update.effective_chat.id, prompt[0], reply_markup=prompt[1])
        else:
            await agent.send(context.bot, update.effective_chat.id, "✓ Izohsiz amaliyot qolmagan")


async def on_sort(update, context):
    q = update.callback_query
    await q.answer()
    if not agent.is_owner(update):
        return
    _, key, idx = q.data.split(":")
    if key == "0":
        return await q.edit_message_text("⏹ To'xtatildi. Davom etish: /sort")
    choice = SORT_OPTS[int(idx)]
    with agent.db() as conn:
        row = conn.execute("SELECT merchant FROM tx WHERE id=?", (key,)).fetchone()
        n = conn.execute("UPDATE tx SET note=?, cat=? WHERE merchant=? AND note IS NULL",
                         (choice, None if choice == "har xil" else choice, row["merchant"])).rowcount if row else 0
    await q.edit_message_text(f"✓ {row['merchant'] if row else '?'}: {n} ta → {choice}")
    await sort_cmd(update, context)


async def money_cmd(update, context):
    if agent.is_owner(update):
        await agent.send(context.bot, update.effective_chat.id, report(f"{agent.now_local():%Y-%m}"))


agent.INITS.append(init)


def register(app):
    app.add_handler(CommandHandler("money", money_cmd))
    app.add_handler(CommandHandler("sort", sort_cmd))
    app.add_handler(CallbackQueryHandler(on_sort, pattern=r"^fin:"))


def context_text() -> str:
    since = (agent.now_local() - agent.timedelta(days=3)).isoformat(timespec="minutes")
    with agent.db() as conn:
        rows = conn.execute("SELECT id, at, amount, merchant FROM tx WHERE note IS NULL AND at>=? "
                            "ORDER BY at DESC LIMIT 8", (since,)).fetchall()
        limits = conn.execute("SELECT * FROM budget").fetchall()
    txs = "\n".join(f"tx {r['id']}: {r['amount']:+.0f} UZS {r['merchant']} {r['at']}" for r in rows) or "(none)"
    return (f"\n\nUnlabelled card transactions (newest first):\n{txs}"
            f"\nDebts: {debts_text().replace(chr(10), '; ') or '(none)'}"
            f"\nMonthly limits: {', '.join(f'{b[0]} {b[1]:.0f}' for b in limits) or '(none)'}")


def handle_actions(result: dict) -> list[str]:
    out = []
    for act in result.get("actions") or []:
        kind, text = act.get("type"), (act.get("text") or "").strip()
        target, amount = (act.get("target") or "").strip().lower(), float(act.get("item_id") or 0)
        cat = OWN if OWN in (text.lower(), target) else target if target in CATS + ["kirim"] else "boshqa"
        if kind == "finance_report":
            out.append(report(text if re.fullmatch(r"\d{4}-\d\d", text) else f"{agent.now_local():%Y-%m}"))
        elif kind == "tx_note":
            with agent.db() as conn:
                row = conn.execute("SELECT amount FROM tx WHERE id=?", (act.get("item_id"),)).fetchone()
                if row and text:
                    conn.execute("UPDATE tx SET note=?, cat=? WHERE id=?", (text, cat, act.get("item_id")))
            out.append(f"💳 {money(row['amount'])} UZS → {text} ({cat})" if row and text else "⚠ amaliyot topilmadi")
            out += budget_alerts(cat) if row and text else []
        elif kind == "cash":
            if amount <= 0 or not text:
                out.append("⚠ Naqd: summa va nima uchunligini ayting")
                continue
            with agent.db() as conn:
                conn.execute("INSERT INTO tx (id, at, amount, kind, merchant, note, cat) VALUES (?,?,?,?,?,?,?)",
                             (-int(time.time() * 1000), agent.now_local().isoformat(timespec="minutes"),
                              amount if cat == "kirim" else -amount, "Naqd", "naqd", text, cat))
            out.append(f"💵 Naqd {'+' if cat == 'kirim' else '−'}{money(amount)} UZS → {text} ({cat})")
            out += budget_alerts(cat)
        elif kind == "debt":
            out.append(add_debt(act.get("target") or "", amount, text.lower(), (act.get("due_at") or "")[:10] or None))
        elif kind == "set_budget":
            name = target if target in CATS + ["jami"] else ""
            with agent.db() as conn:
                if name and amount > 0:
                    conn.execute("INSERT OR REPLACE INTO budget (cat, amount) VALUES (?, ?)", (name, amount))
                elif name:
                    conn.execute("DELETE FROM budget WHERE cat=?", (name,))
            out.append(f"🎯 Oylik limit «{name}»: " + (f"{money(amount)} UZS" if amount > 0 else "olib tashlandi")
                       if name else f"⚠ Limit kategoriyasi: jami, {', '.join(CATS)}")
    return out
