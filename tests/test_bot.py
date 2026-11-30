"""Bot mantig'i testlari: tarmoqsiz, AI'siz, vaqtinchalik bazada.  Ishga tushirish:  venv/bin/python -m unittest discover tests -v"""
import asyncio
import json
import sys
import tempfile
import subprocess
import types
from unittest import mock
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import accounts  # noqa: E402
import agent  # noqa: E402
import daily  # noqa: E402
import finance  # noqa: E402
import gemini  # noqa: E402
import insight  # noqa: E402
import learn  # noqa: E402
import life  # noqa: E402
import tg_user  # noqa: E402

NOW = datetime(2026, 11, 16, 15, 0)   # dushanba, darslardan keyin
LESSONS = [
    {"day": "Mo", "start": "08:00", "end": "09:20", "subject": "Database Design & Development", "room": "232",
     "teacher": "Karimov Aziz", "with": []},
    {"day": "Mo", "start": "13:30", "end": "14:50", "subject": "English", "room": "230", "teacher": "", "with": []},
    {"day": "Th", "start": "11:00", "end": "12:20", "subject": "Professional Practice", "room": "133",
     "teacher": "Kamolov Azizbek", "with": ["25-401 (UZ)"]},
]
HUMO = "💸 Oplata\n➖ {amount} UZS\n📍 {merchant}\n💳 HUMOCARD *1234\n🕓 {t} 16.11.2026\n💰 {bal} UZS"


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id=None, text=None, reply_markup=None, **kw):
        self.sent.append((text, reply_markup))


class Query:
    def __init__(self, data):
        self.data, self.edited = data, []

    async def answer(self):
        pass

    async def edit_message_text(self, text, **kw):
        self.edited.append(text)

    async def edit_message_reply_markup(self, markup=None):
        pass


def act(type_, text="", target="", due_at="", item_id=0):
    return {"type": type_, "text": text, "target": target, "due_at": due_at, "item_id": item_id}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(setattr, agent, "BASE", agent.BASE)
        agent.BASE = Path(self.tmp.name)  # users/<id> papkalari vaqtinchalik joyda
        agent.DB = Path(self.tmp.name) / "t.db"
        accounts.GDB = Path(self.tmp.name) / "bot.db"
        accounts.init()
        with accounts.gdb() as c:
            c.execute("INSERT INTO users (id, name, status) VALUES (1, 'Test', 'active')")
        agent.UID.set(1)
        agent.LESSONS.clear()
        agent.LESSONS[1] = LESSONS
        agent._ready.add(1)  # jadvallar pastda qo'lda yaratiladi
        self.now = NOW
        agent.now_local = lambda: self.now
        agent.is_owner = lambda update: True
        agent.init_db(), finance.init(), learn.init(), life.init(), tg_user.init(), insight.init()
        agent.HISTORY.clear()
        self.bot = Bot()
        self.ctx = types.SimpleNamespace(bot=self.bot, bot_data={"lessons": LESSONS})

    def tearDown(self):
        self.tmp.cleanup()

    def update(self, data=None, lat=None, lon=None, live=None):
        loc = types.SimpleNamespace(latitude=lat, longitude=lon, live_period=live) if lat else None
        msg = types.SimpleNamespace(location=loc, venue=None, chat_id=1)
        return types.SimpleNamespace(callback_query=Query(data) if data else None, effective_message=msg,
                                     effective_chat=types.SimpleNamespace(id=1))

    def texts(self):
        return [t for t, _ in self.bot.sent]


class Core(Base):
    def test_task_reminder_log_complete_delete(self):
        out = agent.apply_actions({"actions": [
            act("add_task", "Hisobot yozish", due_at="2026-11-20T23:59"),
            act("add_reminder", "Onamga qo'ng'iroq", due_at="2026-11-16T18:00"),
            act("add_reminder", "vaqtsiz"), act("log", "Ofisdaman")]})
        self.assertIn("Vazifa #1", out[0])
        self.assertIn("Eslatma #2", out[1])
        self.assertIn("vaqt aniqlanmadi", out[2])
        self.assertEqual(sorted(r["id"] for r in agent.open_items()), [1, 2])
        out = agent.apply_actions({"actions": [act("complete", item_id=1), act("delete", item_id=2), act("complete", item_id=99)]})
        self.assertIn("Yopildi #1", out[0]), self.assertIn("O'chirildi #2", out[1]), self.assertIn("topilmadi", out[2])
        self.assertEqual(agent.open_items(), [])

    def test_bad_model_output_is_rejected(self):
        out = agent.apply_actions({"actions": [act("add_task", "x" * 301), act("add_task", "ok", due_at="yaroqsiz")]})
        self.assertIn("tushunarsiz", out[0])
        self.assertIsNone(agent.open_items()[0]["due_at"])
        self.assertEqual(agent.apply_actions({"actions": None}), [])

    def test_semester_end(self):
        self.assertEqual(len(agent.lessons_on(LESSONS, date(2026, 11, 16))), 2)
        self.assertEqual(len(agent.lessons_on(LESSONS, date(2026, 12, 21))), 2)
        self.assertEqual(agent.lessons_on(LESSONS, date(2026, 12, 28)), [])

    def test_lesson_card(self):
        card = daily.lessons_card(LESSONS, date(2026, 11, 16))
        self.assertIn("☀️ BUGUNGI DARSLAR\n🗓 Dushanba, 16-noyabr", card)
        self.assertIn("🕘 08:00 – 09:20 · 🚪 232\n👨‍🏫 Karimov Aziz", card)
        self.assertIn("📋 Jami 2 ta dars", card)
        self.assertIn("👥 Birga: 25-401", daily.lessons_card(LESSONS, date(2026, 11, 19)))
        self.assertIn("🌙 ERTANGI", daily.lessons_card(LESSONS, date(2026, 11, 17)))
        self.assertIn("Dars yo'q", daily.lessons_card(LESSONS, date(2026, 11, 22)))
        self.assertIn("BUGUNGI", daily.handle_actions({"actions": [act("lessons", due_at="buzuq")]}, LESSONS)[0])

    def test_ai_key_patterns(self):
        found = {p: bool(rx.search(f"mana {k} kalit")) for p, rx in gemini.KEY_RES.items()
                 for k in ["AIza" + "a" * 35] if p == "gemini"}
        self.assertEqual(found, {"gemini": True})
        self.assertFalse(gemini.KEY_RES["gemini"].search("oddiy xabar, AIza qisqa"))
        claude = "sk-ant-api03-" + "b" * 40
        self.assertTrue(gemini.KEY_RES["claude"].search(claude))
        self.assertFalse(gemini.KEY_RES["openai"].search(claude))  # Claude kaliti OpenAI deb olinmasin
        self.assertTrue(gemini.KEY_RES["openai"].search("sk-proj-" + "c" * 40))
        self.assertTrue(gemini.KEY_RES["groq"].search("gsk_" + "d" * 40))

    async def test_one_failing_module_does_not_stop_tick(self):
        called = []

        async def boom(*a):
            raise RuntimeError("yiqildi")

        async def ok(*a):
            called.append(1)
        saved = tg_user.tick, life.tick, daily.tick, learn.tick, agent.google_api.tick, agent.youtube.tick, agent.ask.tick
        tg_user.tick, life.tick = boom, ok
        daily.tick = learn.tick = agent.google_api.tick = agent.youtube.tick = agent.ask.tick = ok
        try:
            with self.assertLogs("day-agent", level="ERROR"):
                await agent.tick(self.ctx)
        finally:
            tg_user.tick, life.tick, daily.tick, learn.tick, agent.google_api.tick, agent.youtube.tick, agent.ask.tick = saved
        self.assertEqual(len(called), 6)

    async def test_evening_failure_is_not_repeated_every_minute(self):
        async def boom(*a, **k):
            raise RuntimeError("AI limiti tugadi")

        async def nothing(*a, **k):
            return LESSONS
        saved = agent.make_plan, agent.fetch_timetable, agent.gemini
        agent.make_plan, agent.fetch_timetable, agent.gemini = boom, nothing, boom
        self.now = datetime(2026, 11, 16, 21, 31)
        try:
            for mod in (tg_user, life, daily, learn, agent.google_api, agent.youtube):
                self.addCleanup(setattr, mod, "tick", mod.tick)
                mod.tick = nothing
            with self.assertLogs("day-agent", level="ERROR"):
                await agent.tick(self.ctx)
            first = len(self.bot.sent)
            await agent.tick(self.ctx)
        finally:
            agent.make_plan, agent.fetch_timetable, agent.gemini = saved
        self.assertGreater(first, 0)
        self.assertEqual(len(self.bot.sent), first)


class Finance(Base):
    def tx(self, i, amount="25.000,00", merchant="KORZINKA", bal="1.200.000,00", t="14:05"):
        return tg_user.save_tx(i, HUMO.format(amount=amount, merchant=merchant, bal=bal, t=t))

    def test_humo_parse_and_duplicate(self):
        tx = self.tx(1)
        self.assertEqual((tx["amount"], tx["merchant"], tx["balance"], tx["at"]), (-25000.0, "KORZINKA", 1200000.0, "2026-11-16T14:05"))
        self.assertIsNone(self.tx(1))
        self.assertIsNone(tg_user.save_tx(2, "Assalomu alaykum"))
        self.assertEqual(finance.balance(), 1200000.0)

    def test_auto_category_after_two_same(self):
        for i in (1, 2):
            self.assertIn("qayerga ketdi", finance.on_new_tx(self.tx(i)))
            finance.handle_actions({"actions": [act("tx_note", "oziq-ovqat", "ovqat", item_id=i)]})
        self.assertIn("avtomatik", finance.on_new_tx(self.tx(3)))
        for i in (10, 11):
            self.tx(i, merchant="P2P HUMO")
            finance.handle_actions({"actions": [act("tx_note", "do'stga", "boshqa", item_id=i)]})
        self.assertIn("qayerga ketdi", finance.on_new_tx(self.tx(12, merchant="P2P HUMO")))

    def test_budget_alerts_once(self):
        finance.handle_actions({"actions": [act("set_budget", target="ovqat", item_id=100000)]})
        self.tx(1, amount="85.000,00")
        out = finance.handle_actions({"actions": [act("tx_note", "tushlik", "ovqat", item_id=1)]})
        self.assertTrue(any("85%" in l for l in out), out)
        self.tx(2, amount="30.000,00")
        out = finance.handle_actions({"actions": [act("tx_note", "kechki", "ovqat", item_id=2)]})
        self.assertTrue(any("🚨" in l for l in out), out)
        self.tx(3, amount="1.000,00")
        self.assertEqual(len(finance.handle_actions({"actions": [act("tx_note", "non", "ovqat", item_id=3)]})), 1)

    def test_debts(self):
        self.assertIn("u sizga 670 000 UZS qaytarishi kerak", finance.add_debt("tursunov", 670000, "berdim", None))
        self.assertIn("u sizga 170 000", finance.add_debt("Tursunov", 500000, "qaytardi", None))
        self.assertIn("hisob yopildi", finance.add_debt("Tursunov", 170000, "qaytardi", None))
        self.assertIn("siz unga 50 000 UZS qaytarishingiz kerak", finance.add_debt("Ali", 50000, "oldim", None))
        self.assertIn("⚠", finance.add_debt("", 0, "berdim", None))

    def test_cash_own_transfer_low_balance_report(self):
        out = finance.handle_actions({"actions": [act("cash", "taksi", "transport", item_id=20000), act("cash", "", "", item_id=0)]})
        self.assertIn("Naqd −20 000", out[0]), self.assertIn("⚠", out[1])
        self.tx(1, amount="500.000,00", merchant="P2P HUMO")
        finance.handle_actions({"actions": [act("tx_note", finance.OWN, item_id=1)]})
        month = f"{NOW:%Y-%m}"
        self.assertEqual(finance.spent(month), 20000)          # o'z kartalar aro o'tkazma xarajat emas
        self.assertIn("Qoldiq kam", finance.on_new_tx(self.tx(2, bal="40.000,00")))
        self.assertNotIn("Qoldiq kam", finance.on_new_tx(self.tx(3, bal="39.000,00")))   # kuniga bir marta
        self.assertIsInstance(finance.report(month), str)
        self.assertIn("UZS", finance.handle_actions({"actions": [act("finance_report", "buzuq")]})[0])


class Study(Base):
    def test_homework_words_and_next_lesson(self):
        self.assertTrue(tg_user.HW_RE.search("Uyga vazifa: 5-mashq"))
        self.assertTrue(tg_user.HW_RE.search("Homework for Monday"))
        self.assertFalse(tg_user.HW_RE.search("Bugun dars 232-xonada"))
        self.assertEqual(tg_user.next_lesson("English", datetime(2026, 11, 16, 15, 0)), datetime(2026, 11, 23, 13, 30))
        self.assertEqual(tg_user.next_lesson("Database", datetime(2026, 11, 16, 7, 0)), datetime(2026, 11, 16, 8, 0))
        self.assertIsNone(tg_user.next_lesson("Yo'q fan", NOW))

    async def test_vocab_cards(self):
        with agent.db() as conn:
            conn.execute("INSERT INTO vocab (lang, word, translation, example, due, added) VALUES ('en','bottleneck','to''siq','ex',?,?)",
                         (NOW.date().isoformat(), NOW.date().isoformat()))
            conn.execute("INSERT INTO vocab (lang, word, translation, example, due, added) VALUES ('ru','попутно','yo''l-yo''lakay','ex',?,?)",
                         ((NOW.date() + timedelta(days=20)).isoformat(), NOW.date().isoformat()))
        self.assertEqual(len(learn.due_cards(["en", "ru"])), 1)
        self.assertTrue(await learn.send_card(self.bot, 1, ["en", "ru"]))
        for day, answer, level, gap in ((0, 1, 1, 1), (1, 1, 2, 3), (4, 0, 0, 1), (5, 1, 1, 1)):
            self.now = NOW + timedelta(days=day)
            await learn.on_card(self.update("voc:1:%d:en,ru" % answer), self.ctx)
            with agent.db() as conn:
                c = conn.execute("SELECT level, due FROM vocab WHERE id=1").fetchone()
            self.assertEqual((c["level"], c["due"]), (level, (self.now.date() + timedelta(days=gap)).isoformat()))
        self.assertIn("takrorlash tugadi", self.texts()[-1])
        upd = self.update("voc:999:1:en")
        await learn.on_card(upd, self.ctx)
        self.assertIn("topilmadi", upd.callback_query.edited[0])

    async def test_vocab_daily_tip(self):
        with agent.db() as conn:
            conn.execute("INSERT INTO vocab (lang, word, translation, example, due, added) VALUES ('en','a','b','c',?,?)", ("2026-11-01", "2026-11-01"))
        self.now = datetime(2026, 11, 16, 12, 5)
        await learn.tick(self.ctx, self.now, 1, True)       # dars paytida jim
        self.assertEqual(self.bot.sent, [])
        await learn.tick(self.ctx, self.now, 1, False)
        await learn.tick(self.ctx, self.now, 1, False)      # kuniga bir marta
        self.assertEqual(len(self.bot.sent), 1)
        self.assertIn("1 ta so'z", self.texts()[0])


class Life(Base):
    def add(self, at, cat, text="x", place=""):
        life.add_activity(datetime.fromisoformat(at), cat, place, text)

    def test_minutes_and_sleep(self):
        self.add("2026-11-15T23:30", "uyqu")
        self.add("2026-11-16T07:00", "yo'l")
        self.add("2026-11-16T08:00", "o'qish")
        self.add("2026-11-16T15:00", "ish")       # o'qish 7 soat emas: eng ko'pi 180 daqiqa
        m = life.minutes(life.rows(date(2026, 11, 15), date(2026, 11, 16)))
        self.assertEqual(m, {"uyqu": 450, "yo'l": 60, "o'qish": 180, "ish": 60})
        self.assertEqual(life.sleep_hours(date(2026, 11, 16)), 7.5)
        self.assertIsNone(life.sleep_hours(date(2026, 11, 15)))
        self.assertEqual(life.minutes([]), {})

    async def test_sleep_from_telegram_presence(self):
        note = life.add_sleep(datetime(2026, 11, 16, 0, 40), datetime(2026, 11, 16, 7, 10))
        self.assertIn("6.5 soat", note), self.assertIn("00:40 da offline, 07:10 da online", note)
        self.assertEqual(life.sleep_hours(date(2026, 11, 16)), 6.5)
        self.add("2026-11-16T23:00", "uyqu", "yotdim")              # qo'lda yozilgan: ikkinchi "uyqu" qo'shilmaydi
        life.add_sleep(datetime(2026, 11, 17, 0, 30), datetime(2026, 11, 17, 7, 0))
        self.assertEqual(life.sleep_hours(date(2026, 11, 17)), 8.0)
        self.add("2026-11-18T02:00", "ish", "tunda ishladim")       # offline, lekin uxlamagan
        self.assertEqual(life.add_sleep(datetime(2026, 11, 17, 23, 0), datetime(2026, 11, 18, 6, 0)), "")
        life.add_sleep(datetime(2026, 11, 18, 23, 0), datetime(2026, 11, 19, 3, 0))    # tunda bir uyg'ondi: ikki bo'lak qo'shiladi
        life.add_sleep(datetime(2026, 11, 19, 3, 20), datetime(2026, 11, 19, 7, 20))
        self.assertEqual(life.sleep_hours(date(2026, 11, 19)), 8.0)

    async def test_presence_tracking(self):
        from telethon.tl.types import UserStatusOffline, UserStatusOnline
        from datetime import timezone
        status = [UserStatusOnline(expires=None)]

        async def fake_client(request):
            return [types.SimpleNamespace(status=status[0])]
        self.addCleanup(tg_user.CLIENTS.pop, 1, None)
        tg_user.CLIENTS[1], tg_user.app = fake_client, types.SimpleNamespace(bot=self.bot)
        await tg_user.presence(datetime(2026, 11, 16, 0, 40))                       # online
        status[0] = UserStatusOffline(was_online=datetime(2026, 11, 15, 19, 41, tzinfo=timezone.utc))   # 00:41 Toshkent
        for h in (1, 3, 6):
            await tg_user.presence(datetime(2026, 11, 16, h, 0))                    # offline: hech narsa yozilmaydi
        self.assertEqual(self.bot.sent, [])
        status[0] = UserStatusOnline(expires=None)
        await tg_user.presence(datetime(2026, 11, 16, 7, 11))                       # ertalab online
        self.assertIn("6.5 soat", self.texts()[0])
        await tg_user.presence(datetime(2026, 11, 16, 12, 0))                       # kunduzgi tanaffus uyqu emas
        status[0] = UserStatusOffline(was_online=datetime(2026, 11, 16, 7, 0, tzinfo=timezone.utc))
        status[0] = UserStatusOnline(expires=None)
        await tg_user.presence(datetime(2026, 11, 16, 16, 30))
        self.assertEqual(len(self.bot.sent), 1)

    async def test_log_remember_actions(self):
        out = await life.handle_actions({"actions": [
            act("log", "Darsda o'tirdim", "o'qish|universitet", "2026-11-16T08:00"),
            act("log", "Nimadir", "noma'lum tur|", ""), act("log", "y" * 301, "ish|"),
            act("remember", "Har kuni 7 da turaman", "odatlar"), act("remember", "Har kuni 7 da turaman", "odatlar")]}, LESSONS)
        rows = life.rows(NOW.date(), NOW.date())
        self.assertEqual([(r["at"][11:], r["cat"], r["place"]) for r in rows], [("08:00", "o'qish", "universitet"), ("15:00", "boshqa", "")])
        self.assertEqual(len(out), 2)
        self.assertEqual(len(life.facts()), 1)
        self.assertIn("Har kuni 7 da turaman", life.context_text())

    async def test_location_flow(self):
        async def addr(lat, lon):
            return "Amir Temur ko'chasi"
        self.addCleanup(setattr, life, "address", life.address)
        life.address = addr
        self.assertIn("Avval lokatsiya", life.name_place("Uy"))
        await life.on_location(self.update(lat=41.3111, lon=69.2797), self.ctx)        # noma'lum joy -> so'raydi
        self.assertIn("Bu qayer?", self.texts()[-1])
        upd = self.update("loc:Universitet")
        await life.on_place_button(upd, self.ctx)
        self.assertIn("Saqlandi: Universitet (o'qish)", upd.callback_query.edited[0])
        self.now = NOW + timedelta(minutes=40)
        await life.on_location(self.update(lat=41.2995, lon=69.2401), self.ctx)        # 3.6 km narida
        self.assertIn("3.6 km, 40 daqiqa oldin", self.texts()[-1])
        self.assertIn("Saqlandi: sport zal (sport)", life.name_place("sport zal", "sport"))
        await life.on_location(self.update(lat=41.3112, lon=69.2798), self.ctx)        # yana universitet: o'zi taniydi
        self.assertIn("📍 Universitet (o'qish)", self.texts()[-1])
        n = len(self.bot.sent)
        await life.on_location(self.update(lat=41.3112, lon=69.2798, live=3600), self.ctx)   # jonli, joy o'zgarmagan -> jim
        self.assertEqual(len(self.bot.sent), n)
        await life.on_location(self.update(lat=41.3050, lon=69.2600, live=3600), self.ctx)   # jonli, yo'lda
        await life.on_location(self.update(lat=41.3040, lon=69.2580, live=3600), self.ctx)   # hali yo'lda -> yozilmaydi
        await life.on_location(self.update(lat=41.2996, lon=69.2402, live=3600), self.ctx)   # sport zalga keldi
        cats = [r["cat"] for r in life.rows(NOW.date(), NOW.date())]
        self.assertEqual(cats, ["o'qish", "sport", "o'qish", "yo'l", "sport"])
        self.assertLess(life.dist_m(41.3111, 69.2797, 41.3112, 69.2798), 20)

    async def test_checkin_buttons(self):
        self.now = datetime(2026, 11, 16, 15, 0)
        await life.tick(self.ctx, self.now, 1, False)            # yozuv yo'q -> so'raydi
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(sum(len(r) for r in self.bot.sent[0][1].inline_keyboard), 9)
        self.now += timedelta(minutes=30)
        await life.tick(self.ctx, self.now, 1, False)            # yaqinda so'ralgan -> jim
        self.assertEqual(len(self.bot.sent), 1)
        upd = self.update("act:1")
        await life.on_quick(upd, self.ctx)
        self.assertIn("15:30 — ish", upd.callback_query.edited[0])
        self.now += timedelta(minutes=80)
        await life.tick(self.ctx, self.now, 1, False)            # yozuvdan keyin 90 daqiqa o'tmagan
        self.assertEqual(len(self.bot.sent), 1)
        self.now += timedelta(minutes=15)
        await life.tick(self.ctx, self.now, 1, True)             # dars paytida so'ramaydi
        self.assertEqual(len(self.bot.sent), 1)
        await life.tick(self.ctx, self.now, 1, False)
        self.assertEqual(len(self.bot.sent), 2)
        self.now = datetime(2026, 11, 17, 3, 0)
        await life.tick(self.ctx, self.now, 1, False)            # tunda so'ramaydi
        self.assertEqual(len(self.bot.sent), 2)

    async def test_no_checkin_while_asleep(self):
        self.add("2026-11-15T23:30", "uyqu")
        self.now = datetime(2026, 11, 16, 9, 30)
        await life.tick(self.ctx, self.now, 1, False)
        self.assertEqual(self.bot.sent, [])
        self.now = datetime(2026, 11, 16, 10, 30)
        await life.tick(self.ctx, self.now, 1, False)
        self.assertEqual(len(self.bot.sent), 1)

    async def test_auto_lesson_log(self):
        self.now = datetime(2026, 11, 16, 8, 5)
        await life.tick(self.ctx, self.now, 1, True)
        await life.tick(self.ctx, self.now + timedelta(minutes=1), 1, True)      # ikkinchi marta yozmaydi
        rows = life.rows(self.now.date(), self.now.date())
        self.assertEqual([(r["at"][11:], r["cat"], r["place"]) for r in rows], [("08:00", "o'qish", "Universitet")])
        self.assertEqual(self.bot.sent, [])

    async def test_auto_lesson_skipped_when_elsewhere_or_logged(self):
        self.now = datetime(2026, 11, 16, 13, 35)
        agent.set_meta("loc_last", json.dumps({"lat": 1, "lon": 1, "at": "2026-11-16T13:20", "name": "Ish", "addr": ""}))
        await life.tick(self.ctx, self.now, 1, True)             # lokatsiya ishda ekanini ko'rsatyapti
        self.assertEqual(life.rows(self.now.date(), self.now.date()), [])
        agent.set_meta("auto_lesson", "")
        agent.set_meta("loc_last", "")
        self.add("2026-11-16T13:32", "ish", "Bugun darsga bormadim")
        await life.tick(self.ctx, self.now, 1, True)             # o'zi yozgan -> ustidan yozmaydi
        self.assertEqual(len(life.rows(self.now.date(), self.now.date())), 1)

    async def test_mood_stats_sheet(self):
        self.add("2026-11-16T09:00", "ish")
        self.add("2026-11-16T11:00", "dam")
        await life.on_quick(self.update("mood:2026-11-16:4"), self.ctx)
        with agent.db() as conn:
            conn.execute("INSERT INTO review (day, score, text) VALUES ('2026-11-16', 7, 'yaxshi') ON CONFLICT(day) DO UPDATE SET "
                         "score=excluded.score, text=excluded.text")
            r = conn.execute("SELECT * FROM review").fetchone()
        self.assertEqual((r["score"], r["mood"]), (7, 4))        # baho kayfiyatni o'chirmaydi
        s = life.stats()
        self.assertIn("baho 7 | kayfiyat 4", s), self.assertIn("ish 2.0s", s)
        tabs = life.sheet_tabs()
        self.assertEqual(set(tabs), {"Kundalik", "Kunlar", "Men haqimda"})
        self.assertTrue(all(len(row) == len(tabs["Kunlar"][0]) for row in tabs["Kunlar"]))
        self.assertEqual(tabs["Kunlar"][1][:3], ["2026-11-16", 7, 4])
        self.assertIn("[ish]", agent.journal(NOW.date()))

    async def test_day_review_needs_data(self):
        self.assertIn("yozuv kam", await life.day_review(LESSONS, NOW.date()))
        self.assertEqual(life.tg_text(NOW.date()), "(no data)")
        await tg_user.on_out(None), await tg_user.on_out(None)
        self.assertIn("2 messages sent, first 15:00", life.tg_text(NOW.date()))


class MultiUser(Base):
    def setUp(self):
        super().setUp()
        import os
        os.environ.setdefault("SECRET_KEY", __import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode())
        self.addCleanup(setattr, accounts, "ADMIN_IDS", accounts.ADMIN_IDS)
        accounts.ADMIN_IDS = [99]

    def test_secrets_are_encrypted(self):
        accounts.add_secret(1, "gemini", "AIza-maxfiy-kalit")
        with accounts.gdb() as c:
            raw = c.execute("SELECT value FROM secrets").fetchone()["value"]
        self.assertNotIn("maxfiy", raw)
        self.assertEqual([k for _, k in accounts.secrets(1, "gemini")], ["AIza-maxfiy-kalit"])
        self.assertEqual(accounts.secrets(2, "gemini"), [])  # boshqa user ko'rmaydi

    async def test_ai_falls_back_to_admin_with_daily_limit(self):
        accounts.add_secret(1, "gemini", "user-key")
        accounts.add_secret(99, "gemini", "admin-key")
        calls = []

        async def fake(keys, parts, schema):
            calls.append(keys)
            if keys == ["user-key"]:
                raise RuntimeError("limit tugagan")
            return "javob"
        self.addCleanup(setattr, gemini, "ask_gemini", gemini.ask_gemini)
        gemini.ask_gemini = fake
        accounts.set_setting("ai_limit", 1)
        self.assertEqual(await gemini.gemini([{"text": "salom"}]), "javob")
        self.assertEqual(calls, [["user-key"], ["admin-key"]])
        self.assertEqual(accounts.used_ai(1), 1)
        with self.assertRaisesRegex(RuntimeError, "limiti"):
            await gemini.gemini([{"text": "yana"}])
        with self.assertRaisesRegex(RuntimeError, "AI javob bermadi"):  # fon vazifasi admin kalitiga o'tmaydi
            await gemini.gemini([{"text": "fon"}], own_only=True)

    def test_json_schema_for_claude(self):
        js = gemini.json_schema(agent.INTENT_SCHEMA)
        self.assertEqual(js["type"], "object")
        self.assertFalse(js["additionalProperties"])
        item = js["properties"]["actions"]["items"]
        self.assertEqual(item["properties"]["item_id"]["type"], "integer")
        self.assertNotIn("propertyOrdering", item)

    async def test_new_user_shares_contact_then_waits_for_admin(self):
        from telegram.ext import ApplicationHandlerStop
        replies = []

        async def reply_text(text, **kw):
            replies.append(text)
        u = types.SimpleNamespace(id=5, first_name="Ali", username="ali", full_name="Ali", is_bot=False)

        def update(contact=None):
            msg = types.SimpleNamespace(contact=contact, reply_text=reply_text)
            return types.SimpleNamespace(effective_user=u, effective_chat=types.SimpleNamespace(type="private"),
                                         message=msg, callback_query=None)
        ctx = types.SimpleNamespace(bot=self.bot)
        self.addCleanup(agent.UID.set, 1)
        with self.assertRaises(ApplicationHandlerStop):
            await accounts.gate(update(), ctx)
        self.assertIn("raqamingizni ulashing", replies[-1])
        with self.assertRaises(ApplicationHandlerStop):  # birovning kontakti qabul qilinmaydi
            await accounts.gate(update(types.SimpleNamespace(user_id=7, phone_number="998900000000")), ctx)
        self.assertEqual(self.bot.sent, [])
        with self.assertRaises(ApplicationHandlerStop):
            await accounts.gate(update(types.SimpleNamespace(user_id=5, phone_number="998901234567")), ctx)
        self.assertIn("Yangi user", self.texts()[-1])
        self.assertIn("+998901234567", self.texts()[-1])
        self.assertEqual((accounts.user(5)["status"], accounts.user(5)["phone"]), ("pending", "998901234567"))

    async def test_errors_are_deduplicated_for_admin(self):
        import admin
        import asyncio
        import logging
        sent = []

        async def notify(bot, text, kb=None):
            sent.append(text)
        self.addCleanup(setattr, admin, "notify", admin.notify)
        self.addCleanup(setattr, admin, "BOT", admin.BOT)
        admin.notify, admin.BOT = notify, self.bot
        handler = admin.AdminLog(level=logging.ERROR)
        for _ in range(2):
            try:
                raise ValueError(f"buzildi {agent.BOT_TOKEN}")
            except ValueError:
                handler.emit(logging.LogRecord("day-agent", logging.ERROR, __file__, 1, "xato", None, sys.exc_info()))
        await asyncio.sleep(0)
        with accounts.gdb() as c:
            self.assertEqual(c.execute("SELECT n FROM errors").fetchone()["n"], 2)
        self.assertEqual(len(sent), 1)
        self.assertIn("ValueError", sent[0])
        self.assertNotIn(agent.BOT_TOKEN, sent[0])


class Evening(Base):
    async def test_evening_plan_waits_until_21_30(self):
        sent = []

        async def plan(*a, **k):
            sent.append(1)
            return "reja"

        async def tt():
            return LESSONS
        for name, fn in (("make_plan", plan), ("fetch_timetable", tt)):
            self.addCleanup(setattr, agent, name, getattr(agent, name))
            setattr(agent, name, fn)
        self.addCleanup(setattr, agent.life, "evening", agent.life.evening)
        agent.life.evening = lambda *a: asyncio.sleep(0)
        for mod in (tg_user, agent.life, agent.daily, agent.learn, agent.google_api, agent.youtube, agent.ask, agent.insight):
            self.addCleanup(setattr, mod, "tick", mod.tick)
            mod.tick = lambda *a: asyncio.sleep(0)
        await agent.user_tick(1, self.ctx, datetime(2026, 11, 16, 21, 29))
        self.assertEqual(sent, [])
        await agent.user_tick(1, self.ctx, datetime(2026, 11, 16, 21, 30))
        self.assertEqual(sent, [1])


class Insight(Base):
    def add_pm(self, chat, name, items):
        """items: [(\"2026-11-16T10:00\", out, text)]"""
        with agent.db() as conn:
            conn.executemany("INSERT INTO pm (chat_id, msg_id, at, out, text) VALUES (?,?,?,?,?)",
                             [(chat, i, at, out, text) for i, (at, out, text) in enumerate(items)])
            conn.execute("INSERT INTO peer (chat_id, name) VALUES (?, ?)", (chat, name))

    def setUp(self):
        super().setUp()
        self.add_pm(10, "Sardor 😎", [("2026-11-16T10:00", 0, None), ("2026-11-16T10:20", 1, "ha bo'pti"),
                                     ("2026-11-16T10:21", 1, "kelaman"), ("2026-11-15T22:05", 1, "yaxshi tun")])
        self.add_pm(11, "Onam", [("2026-11-14T09:00", 0, None), ("2026-11-14T11:00", 1, "xo'p")])

    def test_stats_counts_hours_top_and_reply_time(self):
        st = insight.stats()
        self.assertEqual((st["sent"], st["got"]), (4, 2))
        self.assertEqual(st["heat"][0][10], 2)  # dushanba 10:00
        self.assertEqual(st["top"][0], ("Sardor 😎", 3, 1))
        self.assertEqual(st["reply_min"], 120)  # javoblar: 20 va 120 daqiqa -> mediana (yuqori)
        self.assertEqual([p for p, _ in insight.top_peers()], [10, 11])
        cap = insight.caption(st)
        self.assertIn("Sardor", cap), self.assertIn("10:00", cap), self.assertNotIn("😎", cap)

    def test_dashboard_png(self):
        png = insight.render(insight.stats())
        self.assertEqual(png[:4], b"\x89PNG")

    async def test_style_needs_enough_messages(self):
        self.assertIsNone(await insight.build_style())
        self.assertEqual(insight.style_text(), "")
        agent.set_meta("style", json.dumps({"profile": "short lowercase", "examples": ["ha bo'pti"]}))
        self.assertIn("short lowercase", insight.style_text())
        agent.set_meta("off", json.dumps(["style"]))
        self.assertEqual(insight.style_text(), "")

    async def test_questions_only_when_online_and_three_a_day(self):
        import ask
        sent = []

        async def q():
            sent.append(1)
            return "🧠 savol", None
        for name in ("mute_question", "person_question", "self_question"):
            self.addCleanup(setattr, ask, name, getattr(ask, name))
        ask.mute_question, ask.person_question, ask.self_question = (lambda: asyncio.sleep(0)), q, q
        self.addCleanup(tg_user.ONLINE.pop, 1, None)
        tg_user.ONLINE[1] = False
        await ask.tick(self.ctx, datetime(2026, 11, 16, 10, 0), 1, False)
        self.assertEqual(sent, [])                                    # offline
        tg_user.ONLINE[1] = True
        for h in (10, 11, 13, 16, 19):
            await ask.tick(self.ctx, datetime(2026, 11, 16, h, 0), 1, False)
        self.assertEqual(len(sent), 3)                                # 10, 13, 16 (3 soat oraliq), 19 — limit


class Cinema(Base):
    async def test_showtimes_tashkent_only_grouped_by_cinema(self):
        import cinema
        day = agent.now_local().date() + timedelta(days=1)
        films = [{"@id": "/api/videos/1", "title": "Xudo Asrasin", "slug": "xudo-asrasin"},
                 {"@id": "/api/videos/2", "title": "Xudo asrasin 2", "slug": "xudo-asrasin-2"},
                 {"@id": "/api/videos/3", "title": "Рокки — это я", "originalTitle": "I Play Rocky", "slug": "rocky"}]
        shows = [{"place": "/api/places/1", "startedAt": f"{day}T13:30:00+05:00", "format": "2D", "audioLanguages": ["uz"]},
                 {"place": "/api/places/1", "startedAt": f"{day}T18:00:00+05:00", "format": "2D", "audioLanguages": ["uz"]},
                 {"place": "/api/places/2", "startedAt": f"{day}T15:00:00+05:00", "format": "2D", "audioLanguages": ["uz"]}]
        places = {"places/1": {"name": "Zal 1", "parent": {"shortName": "Panorama"}, "city": "/api/cities/1"},
                  "places/2": {"name": "Chirchiq kino", "parent": None, "city": "/api/cities/12"}}
        asked = []

        async def get(client, path, **params):
            asked.append((path, params))
            return places.get(path) or {"hydra:member": films if path == "videos" else shows}
        saved, cinema.get = cinema.get, get
        try:
            text = (await cinema.handle_actions({"actions": [{"type": "cinema", "text": "xudo asrasin 2", "due_at": f"{day}T00:00"}]}))[0]
            self.assertIn("Xudo asrasin 2", text)
            self.assertIn("Panorama\n13:30, 18:00 · uz", text)
            self.assertNotIn("Chirchiq", text)
            self.assertIn("/movies/xudo-asrasin-2", text)
            self.assertEqual(asked[1][1]["video"], "/api/videos/2")
            self.assertEqual(cinema.find(films, "rokki")["slug"], "rocky")  # lotincha so'rov kirill nomni topadi
            self.assertIn("• Xudo Asrasin", await cinema.showtimes("umuman boshqa narsa", day))
        finally:
            cinema.get = saved

    async def test_youtube_without_google_token(self):
        """recommend() eski global TOKEN ga murojaat qilib NameError berardi."""
        self.assertIn("ulanmagan", await agent.youtube.recommend())


class YouTube(Base):
    async def test_new_videos_skips_shorts_and_videos_without_duration(self):
        now = datetime.now(timezone.utc).isoformat()
        rss = ('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">' +
               "".join(f"<entry><yt:videoId>{v}</yt:videoId><title>{v}</title><published>{now}</published>"
                       f"<author><name>Kanal</name></author></entry>" for v in ("long", "short", "live")) + "</feed>")
        client = types.SimpleNamespace(get=lambda *a, **k: asyncio.sleep(0, types.SimpleNamespace(status_code=200, text=rss)))

        async def api(client, token, path, **params):
            return [{"id": "long", "contentDetails": {"duration": "PT1H2M3S"}},
                    {"id": "short", "contentDetails": {"duration": "PT45S"}},
                    {"id": "live", "contentDetails": {}}]  # 2026-11-30: KeyError 'duration' shu sabab
        saved, agent.youtube.api = agent.youtube.api, api
        try:
            videos = await agent.youtube.new_videos(client, "t", {"UC1": "Kanal"})
        finally:
            agent.youtube.api = saved
        self.assertEqual([(v["id"], v["min"]) for v in videos], [("long", 63)])


class SlowAI(Base):
    async def test_slow_user_tick_does_not_hold_reminders(self):
        gate = asyncio.Event()

        async def slow(*a):
            await gate.wait()
        saved = agent.user_tick
        agent.user_tick = slow
        self.addCleanup(setattr, agent, "user_tick", saved)
        with agent.db() as conn:
            conn.execute("INSERT INTO items (kind, text, due_at) VALUES ('reminder', 'dori ich', '2000-01-01T00:00')")
        t = asyncio.get_running_loop().time()
        with mock.patch("asyncio.wait", lambda tasks, timeout: asyncio.sleep(0, (set(), set(tasks)))):
            await agent.tick(self.ctx)                   # sekin ish fonda qoldi
            first = agent.BUSY[1]
            await agent.tick(self.ctx)                   # yangisi boshlanmaydi
        self.assertIs(agent.BUSY[1], first)
        self.assertTrue(any("dori ich" in t for t, _ in self.bot.sent))
        self.assertLess(asyncio.get_running_loop().time() - t, 5)
        gate.set()
        await first
        self.assertNotIn(1, agent.BUSY)

    async def test_overloaded_model_is_not_retried_with_every_key(self):
        calls = []

        class Client:
            def __init__(self, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def post(self, url, **k):
                calls.append((url.split("/")[-1].split(":")[0], k["headers"]["x-goog-api-key"]))
                return types.SimpleNamespace(status_code=503, text="overloaded")
        with mock.patch.object(gemini.httpx, "AsyncClient", Client):
            with self.assertRaises(RuntimeError):
                await gemini.ask_gemini(["k1", "k2", "k3"], [{"text": "salom"}], None)
        self.assertEqual(len(calls), len(gemini.MODELS))  # har model bir marta, kalitlar bo'yicha emas

    async def test_openai_key_without_credits_is_skipped_for_an_hour(self):
        calls = []

        class Client:
            def __init__(self, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def post(self, url, **k):
                calls.append(url)
                return types.SimpleNamespace(status_code=429, text='{"error": "You have no credits remaining"}')
        self.addCleanup(gemini.BLOCKED.clear)
        with mock.patch.object(gemini.httpx, "AsyncClient", Client):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    await gemini.ask_openai(["sk-x"], [{"text": "salom"}], None, *gemini.OPENAI)
        self.assertEqual(len(calls), 1)


class SelfEdit(Base):
    def setUp(self):
        super().setUp()
        import selfedit
        self.se = selfedit
        self.addCleanup(setattr, accounts, "ADMIN_IDS", accounts.ADMIN_IDS)
        accounts.ADMIN_IDS = [1]
        b = agent.BASE
        (b / "a.py").write_text("def salom():\n    return 'salom'\n")
        for cmd in (["init", "-q", "-b", "main"], ["add", "a.py"],
                    ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "boshlanish"]):
            subprocess.run(["git", "-C", str(b), *cmd], check=True)

    def test_apply_needs_exactly_one_match_and_project_py_files(self):
        files = {"a.py": "x = 1\ny = 1\n"}
        self.assertEqual(self.se.apply(files, [{"file": "a.py", "old": "x = 1", "new": "x = 2"}]), {"a.py": "x = 2\ny = 1\n"})
        self.assertEqual(self.se.apply(files, [{"file": "b.py", "old": "", "new": "z = 3\n"}]), {"b.py": "z = 3\n"})
        for bad in ({"file": "a.py", "old": "= 1", "new": ""},           # 2 marta uchraydi
                    {"file": "a.py", "old": "q", "new": ""},             # yo'q
                    {"file": "../x.py", "old": "", "new": ""},           # loyihadan tashqari
                    {"file": ".env", "old": "", "new": ""},
                    {"file": "a.py", "old": "x = 1", "new": "x = ("}):   # sintaksis xato
            with self.assertRaises(ValueError):
                self.se.apply(files, [bad])

    async def test_retries_bad_edit_then_waits_for_admin_and_deploys(self):
        class Msg:
            async def edit_text(self, text, **k): edits.append(text)
            async def delete(self): pass

        class B(Bot):
            async def send_message(self, chat_id=None, text=None, reply_markup=None, **kw):
                self.sent.append((text, reply_markup))
                return Msg()
        edits, asked, tested = [], [], []
        good = {"file": "a.py", "old": "return 'salom'", "new": "return 'assalomu alaykum'"}
        answers = [{"summary_uz": "-", "commit": "x", "edits": [{"file": "a.py", "old": "yo'q", "new": ""}]},
                   {"summary_uz": "-", "commit": "x", "edits": [good]},
                   {"summary_uz": "Salom o'zgardi", "commit": "Say hi\n\nCo-Authored-By: x",
                    "edits": [{"file": "a.py", "old": "return 'salom'", "new": "return 'assalomu alaykum'"}]}]

        async def ask(keys, parts, schema, timeout=90, models=None):
            self.assertFalse(any("lite" in m for m in models))
            asked.append(parts[0]["text"])
            return json.dumps(answers[len(asked) - 1])

        async def run_tests(job, tree):
            tested.append(tree)
            noise = "Executing <Task pending name='Task-1'> took 0.128 seconds\n" * 50
            return len(tested) > 1, noise + "=" * 70 + "\nERROR: test_x\nTypeError: boom\n" + noise
        bot = B()
        with mock.patch.object(gemini, "ask_gemini", ask), mock.patch.object(self.se, "run_tests", run_tests), \
                mock.patch.object(gemini, "keys_of", lambda uid: {"gemini": ["k"]}):
            await self.se.start(bot, 1, "salomni o'zgartir")
        self.assertIn("could not be applied", asked[1])        # 1-xato Gemini'ga qaytdi
        self.assertIn("TypeError: boom", asked[2])             # test xatosi, asyncio shovqinisiz
        self.assertNotIn("Executing <", asked[2])
        self.assertEqual(len(tested), 2)
        text, kb = bot.sent[-1]
        self.assertIn("Salom o'zgardi", text)
        self.assertIn("assalomu alaykum", text)                  # diff ko'rinadi
        job = kb.inline_keyboard[0][0].callback_data.split(":", 2)[2]
        old = await self.se.git("rev-parse", "HEAD")
        self.assertIn("Commit", await self.se.deploy(job))
        self.assertIn("assalomu alaykum", (agent.BASE / "a.py").read_text())
        msg = await self.se.git("log", "-1", "--format=%B")
        self.assertIn("Say hi", msg)
        self.assertNotIn("Co-Authored-By", msg)
        self.assertEqual((agent.BASE / ".deploy").read_text().split(), [old, await self.se.git("rev-parse", "HEAD")])
        self.assertIn("eskirgan", await self.se.deploy(job))     # ikkinchi marta bosilsa

    async def test_gemini_limit_is_not_reported_as_error(self):
        async def ask(*a, **k):
            raise RuntimeError("limit tugagan (gemini-3.8-flash ReadTimeout)")
        bot = Bot()
        with mock.patch.object(gemini, "ask_gemini", ask), mock.patch.object(gemini, "keys_of", lambda uid: {"gemini": ["k"]}), \
                mock.patch.object(bot, "send_message", side_effect=lambda *a, **k: bot.sent.append(k.get("text") or a[1]) or
                                  types.SimpleNamespace(edit_text=lambda *a, **k: asyncio.sleep(0))):
            with self.assertNoLogs("day-agent", level="ERROR"):
                await self.se.start(bot, 1, "sarhisobni 21:30 da yubor")
        self.assertIn("13:00", bot.sent[-1])
        self.assertIn("sarhisobni 21:30 da yubor", bot.sent[-1])   # Claude Code uchun prompt ham bor

    async def test_deploy_refuses_when_code_changed_meanwhile(self):
        self.se.JOBS["j"] = {"base": "0" * 40, "changed": {"a.py": "x = 1\n"}, "commit": "c"}
        self.assertIn("o'zgargan", await self.se.deploy("j"))
        self.assertFalse((agent.BASE / ".deploy").exists())

    async def test_deploy_result_is_reported_once(self):
        (agent.BASE / ".deploy_result").write_text("rollback " + "a" * 40 + "\n")
        bot = Bot()
        await self.se.check_result(bot)
        await self.se.check_result(bot)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("eski versiyaga qaytarildi", bot.sent[0][0])


class Wiring(unittest.TestCase):
    def test_every_callback_prefix_has_a_handler(self):
        """Har modulning register() i main'da chaqirilganini tekshiradi: assign.register unutilgan edi."""
        from telegram.ext import CallbackQueryHandler
        added = []
        app = types.SimpleNamespace(add_handler=lambda h, group=0: added.append(h), add_error_handler=lambda h: None,
                                    job_queue=types.SimpleNamespace(run_repeating=lambda *a, **k: None),
                                    run_polling=lambda: None)
        builder = types.SimpleNamespace()
        for name in ("token", "concurrent_updates", "post_init", "post_shutdown"):
            setattr(builder, name, lambda *a, **k: builder)
        builder.build = lambda: app
        saved = agent.Application.builder
        agent.Application.builder = lambda: builder
        try:
            agent.main()
        finally:
            agent.Application.builder = saved
        patterns = " ".join(h.pattern.pattern for h in added if isinstance(h, CallbackQueryHandler))
        for prefix in ("dev:", "assign:", "tgl:", "adm:", "set:", "ask:", "voc:", "fin:", "loc:"):
            self.assertIn(prefix, patterns)


if __name__ == "__main__":
    unittest.main()
