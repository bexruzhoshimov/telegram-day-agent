"""Jonli tekshiruv: gap -> AI to'g'ri amalni tanlaydimi. Gemini limitidan ~18 so'rov sarflaydi, bazaga yozmaydi.
Ishga tushirish:  venv/bin/python tests/intent_live.py"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import agent  # noqa: E402

CASES = [
    ("ertaga soat 9 da bankka borishni eslat", "add_reminder"),
    ("juma kunigacha database kurs ishini topshirishim kerak", "add_task"),
    ("hozir ofisdaman, Odoo modul yozyapman", "log"),
    ("yotdim, uxlayman", "log"),
    ("bu oy qancha pul sarfladim", "finance_report"),
    ("Alisherga 200 ming qarz berdim", "debt"),
    ("naqd 15 mingga tushlik qildim", "cash"),
    ("ovqatga oyiga 800 ming limit qo'y", "set_budget"),
    ("ertaga darslarim qanaqa", "lessons"),
    ("zerikdim, youtubeda nima ko'ray", "youtube"),
    ("ertaga kinoteatrga tushmoqchiman, Xudo asrasin 2 kinosini seanslarini ro'yxatini ber", "cinema"),
    ("ertaga soat 15 da Sardor bilan uchrashuv bor, kalendarga qo'y", "add_event"),
    ("bugun kunim samarali o'tdimi", "analyze"),
    ("ruscha so'z o'rgat", "learn"),
    ("Sardorga yoz: 10 daqiqada yetib boraman", "send_message"),
    ("men odatda soat 23 da yotaman", "remember"),
    ("drivedan kurs ishi faylini top", "find_file"),
    ("pochtamda nima yangilik", "mail"),
]


async def main():
    lessons, bad = await agent.fetch_timetable(), 0
    for text, want in CASES:
        got = [a["type"] for a in (await agent.understand(lessons, [{"text": text}]))["actions"]]
        bad += want not in got
        print("OK  " if want in got else "FAIL", text, "->", got)
    print(f"{len(CASES) - bad}/{len(CASES)} to'g'ri")
    sys.exit(bool(bad))


asyncio.run(main())
