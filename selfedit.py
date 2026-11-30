"""Bot o'z kodini o'zi tahrirlaydi: faqat admin so'raganda (💡 yangi imkoniyat yoki /dev <matn>), faqat Gemini bilan.

1. Gemini butun kodni (git'dagi .py fayllar) va so'rovni oladi, o'zgarishlarni qaytaradi (old -> new).
2. O'zgargan nusxa testdan o'tadi: day-agent-test servisi, dayagent-dev user nomidan; /opt/day-agent (.env, sessiyalar,
   bot.db) unga ko'rinmaydi. Qo'llanmasa yoki test yiqilsa, xato Gemini'ga qaytariladi (jami 3 urinish).
3. Adminga diff + ✅ Deploy / ❌ Bekor. ✅: commit, .deploy fayli -> day-agent-deploy servisi (root) botni qayta
   ishga tushiradi; 2 daqiqada ishga tushmasa eski commit'ga qaytaradi, ishlasa GitHub'ga push qiladi (deploy/)."""
import asyncio
import difflib
import html
import json
import logging
import os
import shutil
import time
from pathlib import Path

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import accounts
import agent
import gemini

log = logging.getLogger("day-agent.selfedit")
DEV = Path(os.environ.get("SELFEDIT_DIR", "/opt/day-agent-dev"))  # stage/ jobs/ (bot yozadi), results/ (test servisi)
ATTEMPTS, TEST_WAIT = 3, 420
JOBS: dict[str, dict] = {}  # tayyor, admin javobini kutayotgan o'zgarishlar
BUSY: set[int] = set()

PROMPT = """You are changing the source code of this Telegram bot (Python 3.12, python-telegram-bot 22, Telethon,
SQLite, httpx). The admin asked for this (in Uzbek):

{request}

Rules:
- Make the smallest change that does it. Follow the existing style: plain functions, no new abstractions, comments
  and user-facing texts in Uzbek (Latin script). No new dependencies: only packages from requirements.txt.
- Add or update a test in tests/test_bot.py; the whole suite must pass with `python -m unittest discover tests`
  and tests must not use the network.
- If a test fails, check the test you wrote too: fakes must match what the code awaits (async methods for
  Telegram calls); the Bot fake in tests/test_bot.py shows how.
- Never read, log or send secrets (.env, tokens, sessions, API keys) and never touch users' data files.
- Each edit replaces "old" with "new" in "file". "old" is copied exactly from the current file (same indentation),
  occurs exactly once in it and is short: just the lines around the change. For a new file: old = "" and new = the
  whole file. Only .py files.
- summary_uz: 2-4 lines in Uzbek for the admin: what changed and how to use it.
- commit: an English git commit message: a subject line, a blank line, then a short body explaining why.
{feedback}
Current files:

{code}"""
EDIT_SCHEMA = {"type": "OBJECT", "properties": {
    "summary_uz": {"type": "STRING"}, "commit": {"type": "STRING"},
    "edits": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "file": {"type": "STRING"}, "old": {"type": "STRING"}, "new": {"type": "STRING"}},
        "required": ["file", "old", "new"]}}},
    "required": ["summary_uz", "commit", "edits"]}


async def git(*args: str) -> str:
    p = await asyncio.create_subprocess_exec("git", "-C", str(agent.BASE), *args, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT)
    out = (await p.communicate())[0].decode().strip()
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])}: {out[-300:]}")
    return out


def apply(files: dict[str, str], edits: list[dict]) -> dict[str, str]:
    """O'zgargan fayllar {nom: yangi matn}; qo'llab bo'lmasa ValueError (sababi Gemini'ga qaytadi)."""
    out: dict[str, str] = {}
    for e in edits:
        name, old, new = e["file"].strip(), e["old"], e["new"]
        p = Path(name)
        if p.is_absolute() or ".." in p.parts or p.suffix != ".py" or any(s.startswith(".") for s in p.parts):
            raise ValueError(f"{name}: faqat loyiha ichidagi .py fayllarni o'zgartirish mumkin")
        text = out.get(name, files.get(name))
        if text is None:
            if old:
                raise ValueError(f"{name}: bunday fayl yo'q (yangi fayl uchun old bo'sh bo'lsin)")
            out[name] = new
            continue
        n = text.count(old) if old else 0
        if n != 1:
            raise ValueError(f"{name}: \"old\" faylda {n} marta uchradi, aniq 1 marta bo'lishi kerak: {old[:200]!r}")
        out[name] = text.replace(old, new)
    if not out:
        raise ValueError("hech qanday o'zgarish yo'q")
    for name, text in out.items():
        try:
            compile(text, name, "exec")
        except SyntaxError as e:
            raise ValueError(f"{name}: sintaksis xato {e.lineno}-qatorda: {e.msg}") from None
    return out


async def run_tests(job: str, tree: dict[str, str]) -> tuple[bool, str]:
    """Nusxani jobs/ ga qo'yadi va day-agent-test servisining natijasini kutadi."""
    stage = DEV / "stage" / job
    for name, text in tree.items():
        f = stage / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    stage.rename(DEV / "jobs" / job)  # bir harakatda: servis yarim yozilgan nusxani ko'rmaydi
    result = DEV / "results" / f"{job}.txt"
    try:
        for _ in range(TEST_WAIT // 3):
            await asyncio.sleep(3)
            if result.exists():
                status, _, out = result.read_text().partition("\n")
                return status == "OK", out
        return False, "test servisi javob bermadi (serverda day-agent-test.service ishlayaptimi?)"
    finally:
        shutil.rmtree(DEV / "jobs" / job, ignore_errors=True)


def make_diff(files: dict[str, str], changed: dict[str, str]) -> str:
    return "".join("".join(difflib.unified_diff(files.get(n, "").splitlines(True), t.splitlines(True), f"a/{n}", f"b/{n}"))
                   for n, t in changed.items())


async def start(bot, uid: int, request: str):
    if uid in BUSY:
        return await bot.send_message(uid, "⏳ Oldingi so'rov ustida ishlayapman, tugashini kuting.")
    BUSY.add(uid)
    msg = await bot.send_message(uid, "🛠 Kodni yozyapman (Gemini). 2–6 daqiqa...")
    try:
        await work(bot, uid, request, msg)
    except Exception as e:
        if "limit tugagan" in str(e):  # bepul tarif: kunlik limit tugagan yoki model band — kod xatosi emas, 🚨 kerak emas
            log.warning("selfedit: %s", e)
            reason = ("Gemini bepul limiti tugagan yoki model band. Kunlik limit Toshkent vaqti bilan ~13:00 da "
                      "yangilanadi, keyin qayta yuboring.")
        else:
            log.exception("selfedit")
            reason = str(e)[:300]
        await bot.send_message(uid, f"⚠ O'zim yoza olmadim: {reason}\n\n{agent.IMPROVE_HEAD}{request}")
    finally:
        BUSY.discard(uid)


async def work(bot, uid: int, request: str, msg):
    base = await git("rev-parse", "HEAD")
    names = [n for n in (await git("ls-files", "*.py")).splitlines() if n]
    files = {n: (agent.BASE / n).read_text() for n in names}
    keys = gemini.keys_of(uid)["gemini"]
    if not keys:
        raise RuntimeError("Gemini kaliti yo'q (⚙️ Sozlamalar → 🔑 AI kalitlar)")
    code = "\n\n".join(f"=== {n} ===\n{t}" for n, t in files.items())
    feedback, job = "", f"{int(time.time())}-{uid}"
    for attempt in range(1, ATTEMPTS + 1):
        if attempt > 1:
            await msg.edit_text(f"🛠 {attempt}-urinish: oldingisi ishlamadi, tuzatyapman...\n\n{feedback[:600]}")
        res = json.loads(await gemini.ask_gemini(keys, [{"text": PROMPT.format(
            request=request, feedback=feedback, code=code)}], EDIT_SCHEMA, timeout=300,
            models=[m for m in gemini.MODELS if "lite" not in m]))  # lite modellar kod uchun juda kuchsiz
        try:
            changed = apply(files, res["edits"])
        except ValueError as e:
            feedback = (f"\nYour previous answer could not be applied: {e}\nPrevious answer:\n"
                        f"{json.dumps(res, ensure_ascii=False)[:20000]}\nReturn the corrected full answer, with edits "
                        "against the current files below.\n")
            continue
        await msg.edit_text(f"🧪 {attempt}-urinish: testlar ishlayapti...")
        ok, out = await run_tests(f"{job}-{attempt}", {**files, **changed})
        if ok:
            break
        # asyncio debug ogohlantirishlari ("Executing <Task...> took 0.1 seconds") xatoni ko'mib yuboradi
        out = "\n".join(l for l in out.splitlines() if not (l.startswith("Executing <") and " took " in l))
        out = out[out.find("=" * 70):] if "=" * 70 in out else out
        feedback = (f"\nYour previous answer was applied but the tests failed:\n{out[-4000:]}\nPrevious answer:\n"
                    f"{json.dumps(res, ensure_ascii=False)[:20000]}\nReturn the corrected full answer, with edits "
                    "against the current files below (not against your previous result).\n")
    else:
        return await msg.edit_text(f"⚠ {ATTEMPTS} urinishda ham chiqmadi.\n\n{feedback[:1500]}\n\n"
                                   f"{agent.IMPROVE_HEAD}{request}")
    commit = "\n".join(l for l in res["commit"].strip().splitlines() if not l.lower().startswith("co-authored-by"))
    JOBS[job] = {"base": base, "changed": changed, "request": request,
                 "commit": f"{commit}\n\nWritten by the bot itself (Gemini) on the admin's request."}
    diff = make_diff(files, changed)
    lines = diff.splitlines()
    plus = sum(l.startswith("+") and not l.startswith("+++") for l in lines)
    minus = sum(l.startswith("-") and not l.startswith("---") for l in lines)
    text = (f"✅ Tayyor, testlar o'tdi ({attempt}-urinish).\n\n{res['summary_uz']}\n\n"
            f"📄 {', '.join(changed)} · +{plus} / -{minus} qator")
    kb = Kb([[Btn("✅ Deploy", callback_data=f"dev:ok:{job}"), Btn("❌ Bekor", callback_data=f"dev:no:{job}")]])
    await msg.delete()
    if len(diff) <= 3300:
        await bot.send_message(uid, f"{html.escape(text, False)}\n\n<pre>{html.escape(diff, False)}</pre>", parse_mode="HTML",
                               reply_markup=kb)
    else:
        await bot.send_document(uid, diff.encode(), filename="ozgarish.diff")
        await bot.send_message(uid, text, reply_markup=kb)


async def deploy(job: str) -> str:
    j = JOBS.pop(job, None)
    if not j:
        return "⌛ Bu o'zgarish eskirgan (bot qayta ishga tushgan). So'rovni qaytadan yuboring."
    head = await git("rev-parse", "HEAD")
    if head != j["base"]:
        return "⚠ Shu orada kod o'zgargan — so'rovni qaytadan yuboring."
    if await git("status", "--porcelain", "--untracked-files=no"):
        return "⚠ Serverda commit qilinmagan o'zgarish bor, deploy qilmadim."
    for name, text in j["changed"].items():
        f = agent.BASE / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    await git("add", "--", *j["changed"])
    await git("-c", "user.name=Day Agent bot", "-c", "user.email=day-agent-bot@localhost", "commit", "-q", "-m", j["commit"])
    new = await git("rev-parse", "HEAD")
    tmp = agent.BASE / ".deploy.tmp"
    tmp.write_text(f"{head} {new}\n")
    tmp.rename(agent.BASE / ".deploy")  # day-agent-deploy.path shuni kutadi
    return f"🚀 Commit {new[:7]} qilindi. Bot qayta ishga tushyapti, 1–3 daqiqada natijani yozaman."


async def check_result(bot):
    """day-agent-deploy natijasi (har tick'da): adminga xabar."""
    f = agent.BASE / ".deploy_result"
    if not f.exists():
        return
    words = f.read_text().split()
    f.unlink()
    status, sha = (words + ["", ""])[:2]
    if status == "ok":
        text = f"✅ Yangi kod ({sha[:7]}) ishlayapti" + (" va GitHub'ga push qilindi." if "pushed" in words else
                                                           ", lekin GitHub'ga push bo'lmadi (serverda qoldi).")
    else:
        text = f"⚠ Yangi kod ({sha[:7]}) ishga tushmadi — eski versiyaga qaytarildi. Loglar: /admin → ⚠️ Xatolar"
    await admin.notify(bot, text)


async def dev_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not accounts.is_admin():
        return
    request = " ".join(context.args or []).strip()
    if not request:
        return await update.message.reply_text("Nimani o'zgartiray? Masalan: /dev eslatmaga har kuni takrorlash qo'sh")
    asyncio.create_task(start(context.bot, update.effective_user.id, request))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not accounts.is_admin():
        return
    _, action, job = q.data.split(":", 2)
    await q.edit_message_reply_markup(None)
    if action == "no":
        JOBS.pop(job, None)
        return await q.message.reply_text("❌ Bekor qilindi, kod o'zgarmadi.")
    try:
        await q.message.reply_text(await deploy(job))
    except Exception as e:
        log.exception("selfedit deploy")
        await q.message.reply_text(f"⚠ Deploy bo'lmadi: {str(e)[:300]}")


def register(app):
    app.add_handler(CommandHandler("dev", dev_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^dev:"))


import admin  # noqa: E402
