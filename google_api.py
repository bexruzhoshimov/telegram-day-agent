"""Google: Calendar (reja + uchrashuv qo'shish), Gmail (yangi xatlar), Tasks (ikki tomonlama sinxron), Drive (fayl qidirish)."""
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta

import httpx

import agent
import life
from youtube import access_token, token_file

log = logging.getLogger("day-agent.google")
CAL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
TASKS = "https://tasks.googleapis.com/tasks/v1/lists/@default/tasks"
DRIVE = "https://www.googleapis.com/drive/v3/files"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
_tokens: dict[int, dict] = {}  # uid -> {"value", "until"}
# avtomatik xatlar (bildirishnoma, reklama) uchun xabar yuborilmaydi; so'ralganda baribir ko'rinadi
NOISE = re.compile(r"no-?reply|notif|newsletter|marketing|mailer|promo|digest|@(e\.|email\.|mail\.|news\.)|canva|accounts\.google", re.I)

INSTRUCTION = """
- add_event: the user wants a meeting or event put in their Google Calendar ("juma 15:00 ga uchrashuv qo'y"). text = title,
  due_at = start YYYY-MM-DDTHH:MM, item_id = duration in minutes (60 if not said). Use add_reminder instead when
  the user only wants to be reminded about something.
- mail: the user asks about their email or unread letters. No other fields needed.
- find_file: the user looks for a file in their Google Drive. text = words from the file name."""


async def call(method: str, url: str, **kw) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        tok = _tokens.setdefault(agent.UID.get(), {"value": "", "until": 0.0})
        if tok["until"] < time.time():
            tok.update(value=await access_token(client), until=time.time() + 3000)
        resp = await client.request(method, url, headers={"Authorization": f"Bearer {tok['value']}"}, **kw)
    if resp.status_code >= 300:
        raise RuntimeError(f"Google {resp.status_code}: {resp.text[:200]}")
    return resp.json() if resp.content else {}


# ---------- Calendar ----------
async def refresh_calendar():
    """Keyingi 7 kunlik uchrashuvlarni meta'ga yozadi: reja, brifing va AI konteksti shundan o'qiydi."""
    today = agent.now_local().date()
    data = await call("GET", CAL, params={
        "timeMin": f"{today}T00:00:00+05:00", "timeMax": f"{today + timedelta(days=7)}T00:00:00+05:00",
        "singleEvents": "true", "orderBy": "startTime", "maxResults": 50, "timeZone": "Asia/Tashkent"})
    events = [{"day": (e["start"].get("dateTime") or e["start"]["date"])[:10],
               "start": e["start"].get("dateTime", "")[11:16], "end": e["end"].get("dateTime", "")[11:16],
               "title": e.get("summary", "(nomsiz)")} for e in data.get("items", [])
              if e.get("extendedProperties", {}).get("private", {}).get("dayagent") != "lesson"]  # darslar alohida
    agent.set_meta("calendar", json.dumps(events, ensure_ascii=False))


async def sync_lessons(lessons: list[dict]):
    """Dars jadvalini kalendarga haftalik takrorlanuvchi qilib yozadi; o'zi yaratgan eski darslarni almashtiradi."""
    old = await call("GET", CAL, params={"privateExtendedProperty": "dayagent=lesson", "maxResults": 250})
    for e in old.get("items", []):
        await call("DELETE", f"{CAL}/{e['id']}")
    today = agent.now_local().date()
    for l in lessons:
        d = today + timedelta(days=(agent.DAYS.index(l["day"]) - today.weekday()) % 7)
        await call("POST", CAL, json={
            "summary": l["subject"], "location": f"{l['room']}-xona",
            "start": {"dateTime": f"{d}T{l['start']}:00", "timeZone": "Asia/Tashkent"},
            "end": {"dateTime": f"{d}T{l['end']}:00", "timeZone": "Asia/Tashkent"},
            "recurrence": [f"RRULE:FREQ=WEEKLY;UNTIL={agent.SEMESTER_END:%Y%m%d}T185959Z"],  # semestr oxirigacha
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 10}]},
            "extendedProperties": {"private": {"dayagent": "lesson"}}})


def events_on(day) -> str:
    events = [e for e in json.loads(agent.get_meta("calendar") or "[]") if e["day"] == day.isoformat()]
    return "\n".join(f"{e['start']}-{e['end']} {e['title']}" if e["start"] else f"kun bo'yi: {e['title']}"
                     for e in events)


def context_text() -> str:
    today = agent.now_local().date()
    days = [(today + timedelta(days=i)) for i in range(7)]
    lines = [f"{d.isoformat()}:\n{events_on(d)}" for d in days if events_on(d)]
    return "\n\nGoogle Calendar events, next 7 days:\n" + ("\n".join(lines) or "(none)")


async def add_event(title: str, start: str, minutes: int) -> str:
    begin = datetime.fromisoformat(start).replace(tzinfo=None)
    end = begin + timedelta(minutes=minutes if 5 <= minutes <= 720 else 60)
    await call("POST", CAL, json={"summary": title,
                                  "start": {"dateTime": begin.isoformat(), "timeZone": "Asia/Tashkent"},
                                  "end": {"dateTime": end.isoformat(), "timeZone": "Asia/Tashkent"}})
    await refresh_calendar()
    return f"📆 Kalendarga qo'shildi: {begin:%d.%m %H:%M}–{end:%H:%M} {title}"


# ---------- Gmail ----------
async def unread(limit: int = 8) -> list[dict]:
    data = await call("GET", GMAIL, params={"q": "is:unread in:inbox category:primary newer_than:3d",
                                            "maxResults": limit})
    mails = []
    for m in data.get("messages", []):
        x = await call("GET", f"{GMAIL}/{m['id']}", params={"format": "metadata",
                                                            "metadataHeaders": ["From", "Subject"]})
        head = {h["name"]: h["value"] for h in x["payload"]["headers"]}
        sender = head.get("From", "")
        mails.append({"id": m["id"], "auto": bool(NOISE.search(sender)),
                      "from": sender.split("<")[0].strip(' "') or sender,
                      "subject": head.get("Subject", "(mavzusiz)"), "snippet": x.get("snippet", "")[:140]})
    return mails


def fmt_mails(mails: list[dict]) -> str:
    return "\n\n".join(f"✉️ {m['from']} — {m['subject']}\n{m['snippet']}" for m in mails)


# ---------- Tasks: bot vazifalari <-> Google Tasks ----------
async def sync_tasks() -> list[str]:
    """Botdagi vazifani Google Tasks'ga chiqaradi, u yerda qo'shilgan/yopilganini botga oladi."""
    remote = (await call("GET", TASKS, params={"showCompleted": "true", "showHidden": "true",
                                               "maxResults": 100})).get("items", [])
    by_id, closed = {t["id"]: t for t in remote}, []
    if not agent.get_meta("g_tasks_base"):  # birinchi sinxron: Google'dagi eski vazifalar botga olinmaydi
        with agent.db() as conn:
            conn.executemany("INSERT OR IGNORE INTO seen (key) VALUES (?)", [(f"gtask:{t['id']}",) for t in remote])
        agent.set_meta("g_tasks_base", agent.now_local().isoformat())
    with agent.db() as conn:
        old = {r["key"][6:] for r in conn.execute("SELECT key FROM seen WHERE key LIKE 'gtask:%'")}
    with agent.db() as conn:
        rows = conn.execute("SELECT id, text, due_at, done, gid FROM items WHERE kind='task'").fetchall()
    for r in rows:
        t = by_id.get(r["gid"])
        if not r["gid"] and not r["done"]:
            body = {"title": r["text"][:900], **({"due": r["due_at"][:10] + "T00:00:00.000Z"} if r["due_at"] else {})}
            gid = (await call("POST", TASKS, json=body))["id"]
            with agent.db() as conn:
                conn.execute("UPDATE items SET gid=? WHERE id=?", (gid, r["id"]))
        elif t and t["status"] == "completed" and not r["done"]:
            with agent.db() as conn:
                conn.execute("UPDATE items SET done=1 WHERE id=?", (r["id"],))
            closed.append(r["text"])
        elif t and t["status"] == "needsAction" and r["done"]:
            await call("PATCH", f"{TASKS}/{r['gid']}", json={"status": "completed"})
    known = {r["gid"] for r in rows if r["gid"]} | old
    for t in remote:
        if t["id"] not in known and t["status"] == "needsAction" and t.get("title", "").strip():
            with agent.db() as conn:
                conn.execute("INSERT INTO items (kind, text, due_at, created_at, gid) VALUES ('task', ?, ?, ?, ?)",
                             (t["title"].strip(), t["due"][:10] + "T23:59" if t.get("due") else None,
                              agent.now_local().isoformat(timespec="minutes"), t["id"]))
    return closed


# ---------- Sheets: xarajatlar jadvali ----------
async def sync_sheet() -> str:
    """HUMO amaliyotlarini Google Sheets'ga yozadi (Amaliyotlar, Oylar, Yo'nalishlar). Havolani qaytaradi."""
    sid = agent.get_meta("sheet_id")
    if not sid:
        tabs = [{"properties": {"title": t}} for t in ("Amaliyotlar", "Oylar", "Yo'nalishlar", "Qarzlar")]
        sid = (await call("POST", SHEETS, json={"properties": {"title": "Xarajatlar — day-agent"},
                                                "sheets": tabs}))["spreadsheetId"]
        agent.set_meta("sheet_id", sid)
    with agent.db() as conn:
        rows = conn.execute("SELECT * FROM tx ORDER BY at DESC").fetchall()
        debts = conn.execute("SELECT at, person, amount, kind, due_at FROM debt ORDER BY at DESC").fetchall()
    months: dict[str, list[float]] = {}   # oy -> [kirim, chiqim, o'z o'tkazma]
    groups: dict[tuple[str, str], float] = {}
    for r in rows:
        m = months.setdefault(r["at"][:7], [0, 0, 0])
        if (r["cat"] or r["note"] or "").lower().startswith("o'z o'tkazma"):
            m[2] += abs(r["amount"]) / 2
        elif r["amount"] > 0:
            m[0] += r["amount"]
        else:
            m[1] -= r["amount"]
            key = (r["at"][:7], r["cat"] or "izohsiz")
            groups[key] = groups.get(key, 0) - r["amount"]
    data = {
        "Amaliyotlar": [["Sana", "Vaqt", "Summa", "Turi", "Joy", "Kategoriya", "Izoh", "Qoldiq"]] + [
            [r["at"][:10], r["at"][11:], r["amount"], r["kind"], r["merchant"], r["cat"] or "", r["note"] or "",
             r["balance"] if r["balance"] is not None else ""] for r in rows],
        "Qarzlar": [["Sana", "Kim", "Summa (+ menga qarzdor)", "Turi", "Muddat"]] + [
            [d["at"][:10], d["person"], d["amount"], d["kind"], d["due_at"] or ""] for d in debts],
        "Oylar": [["Oy", "Kirim", "Chiqim", "Farq", "O'z kartalar aro"]] + [
            [k, v[0], v[1], v[0] - v[1], v[2]] for k, v in sorted(months.items(), reverse=True)],
        "Yo'nalishlar": [["Oy", "Kategoriya", "Chiqim"]] + [
            [k[0], k[1], v] for k, v in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[1]), reverse=True)],
    }
    data.update(life.sheet_tabs())
    try:
        have = {s["properties"]["title"] for s in (await call("GET", f"{SHEETS}/{sid}", params={"fields": "sheets.properties.title"}))["sheets"]}
        if missing := [t for t in data if t not in have]:
            await call("POST", f"{SHEETS}/{sid}:batchUpdate", json={"requests": [{"addSheet": {"properties": {"title": t}}} for t in missing]})
        await call("POST", f"{SHEETS}/{sid}/values:batchClear", json={"ranges": list(data)})
    except RuntimeError as e:
        if "404" in str(e):
            agent.set_meta("sheet_id", "")  # jadval o'chirilgan: keyingi safar yangisi yaratiladi
        raise
    await call("POST", f"{SHEETS}/{sid}/values:batchUpdate", json={
        "valueInputOption": "RAW", "data": [{"range": f"'{t}'!A1", "values": v} for t, v in data.items()]})
    return f"https://docs.google.com/spreadsheets/d/{sid}"


# ---------- Drive ----------
async def find_file(words: str) -> str:
    terms = [w.replace("\\", "").replace("'", "\\'") for w in words.split() if w][:5]
    if not terms:
        return "⚠ Fayl nomidan so'z ayting"
    q = " and ".join(f"name contains '{w}'" for w in terms) + " and trashed=false"
    files = (await call("GET", DRIVE, params={"q": q, "pageSize": 5, "orderBy": "modifiedTime desc",
                                              "fields": "files(name,webViewLink,modifiedTime)"})).get("files", [])
    if not files:
        return f"📁 Drive'da \"{words}\" topilmadi"
    return "📁 Drive'dan topildi:\n" + "\n".join(f"• {f['name']} ({f['modifiedTime'][:10]})\n{f['webViewLink']}"
                                                 for f in files)


# ---------- agent.py bilan bog'lanish ----------
async def handle_actions(result: dict) -> list[str]:
    out = []
    for act in result.get("actions") or []:
        kind, text = act.get("type"), (act.get("text") or "").strip()
        if kind not in ("add_event", "mail", "find_file"):
            continue
        try:
            if not token_file().exists():
                out.append("⚠ Google ulanmagan (google_login.py)")
            elif kind == "add_event":
                out.append(await add_event(text, act.get("due_at") or "", int(act.get("item_id") or 60))
                           if text and act.get("due_at") else "⚠ Uchrashuv nomi va vaqtini ayting")
            elif kind == "mail":
                mails = await unread()
                out.append("📧 O'qilmagan xatlar:\n\n" + fmt_mails(mails) if mails else "📧 O'qilmagan muhim xat yo'q")
            else:
                out.append(await find_file(text))
        except Exception as e:
            log.exception("google %s", kind)
            out.append(f"⚠ {kind}: {str(e)[:200]}")
    return out


async def tick(context, now: datetime, owner_id: int, in_lesson: bool):
    if not token_file().exists():
        return
    try:
        if now.minute % 5 == 0 and agent.get_meta("g_tasks") != f"{now:%H:%M}":
            agent.set_meta("g_tasks", f"{now:%H:%M}")
            closed = await sync_tasks()
            if closed:
                await agent.send(context.bot, owner_id, "✓ Google Tasks'da yopilgan:\n" + "\n".join(closed))
        if agent.get_meta("g_hour") != f"{now:%Y-%m-%d-%H}" and not in_lesson:
            agent.set_meta("g_hour", f"{now:%Y-%m-%d-%H}")
            lessons = agent.lessons()
            tt_hash = hashlib.sha1(f"{json.dumps(lessons, sort_keys=True)}{agent.SEMESTER_END}".encode()).hexdigest()
            if lessons and agent.get_meta("cal_lessons") != tt_hash:  # jadval o'zgarsa kalendar ham yangilanadi
                await sync_lessons(lessons)
                agent.set_meta("cal_lessons", tt_hash)
            await refresh_calendar()
            with agent.db() as conn:
                n = str(conn.execute("SELECT (SELECT COUNT(*) || ':' || COUNT(note) FROM tx) || ':' || "
                                     "(SELECT COUNT(*) FROM debt)").fetchone()[0])
            if agent.get_meta("sheet_n") != n:  # yangi amaliyot yoki izoh bo'lsa jadval yangilanadi
                try:
                    await sync_sheet()
                    agent.set_meta("sheet_n", n)
                except RuntimeError as e:  # Sheets ruxsati/API yo'q bo'lsa pochta tekshiruvi to'xtamasin
                    log.warning("Sheets yangilanmadi: %s", str(e)[:150])
            fresh = []
            for m in await unread():
                with agent.db() as conn:
                    new = conn.execute("INSERT OR IGNORE INTO seen (key) VALUES (?)", (f"gmail:{m['id']}",)).rowcount
                if new and not m["auto"]:
                    fresh.append(m)
            if fresh:
                await agent.send(context.bot, owner_id, "📧 Yangi xatlar:\n\n" + fmt_mails(fresh))
    except RuntimeError as e:
        if "ruxsati yaroqsiz" in str(e) and agent.get_meta("g_expired") != f"{now:%Y-%m-%d}":
            agent.set_meta("g_expired", f"{now:%Y-%m-%d}")
            await agent.send(context.bot, owner_id, "⚠ Google ruxsati tugagan. Kompyuterda: "
                                                    "cd ~/day-agent && ./venv/bin/python google_login.py")
        raise
