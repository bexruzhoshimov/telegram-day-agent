"""Kino: afisha.uz ochiq API'sidan Toshkent kinoteatrlaridagi seanslar (kalit kerak emas)."""
import asyncio
import logging
import re
from datetime import date, datetime
from difflib import SequenceMatcher

import httpx

import agent

log = logging.getLogger("day-agent.cinema")
API = "https://www.afisha.uz/api"
TASHKENT = "/api/cities/1"
PLACES: dict[str, tuple[str, str]] = {}  # zal -> (kinoteatr nomi, shahar); o'zgarmaydi, qayta so'ralmaydi
CYR = str.maketrans(dict(zip("абвгдеёзийклмнопрстуфхыэқғўҳ", "abvgdeeziyklmnoprstufxieqgoh"), ж="j", ц="ts", ч="ch", ш="sh",
                         щ="sh", ю="yu", я="ya", ь="", ъ=""))  # foydalanuvchi lotinda yozadi, afishada nomlar ko'pincha kirillda

INSTRUCTION = """
- cinema: the user asks for movie showtimes in cinemas, or what films are on in cinemas. text = the film title without
  words like "kino" or "film": an Uzbek film as the user said it, a foreign film by its original English title
  ("" when the user asks what is on in general). due_at = the day asked about as
  YYYY-MM-DDT00:00 (today when no day is named)."""


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower().translate(CYR)).strip()


def find(films: list[dict], wish: str) -> dict | None:
    """So'ralgan nomga eng o'xshash film (asl, ruscha va muqobil nomlar bo'yicha); o'xshashi bo'lmasa None."""
    w = norm(wish)

    def score(f):
        names = [n for n in map(norm, (f.get("title"), f.get("originalTitle"), f.get("alternativeTitle"))) if n]
        return max((max(SequenceMatcher(None, w, n).ratio(), 0.8 if w in n else 0) for n in names), default=0)

    best = max(films, key=score, default=None)
    return best if best and w and score(best) >= 0.6 else None


async def get(client, path, **params) -> dict:
    resp = await client.get(f"{API}/{path}", params=params,
                            headers={"Accept": "application/ld+json", "User-Agent": "Mozilla/5.0"})
    if resp.status_code != 200:
        raise RuntimeError(f"afisha.uz {resp.status_code}")
    return resp.json()


async def place(client, iri: str) -> tuple[str, str]:
    if iri not in PLACES:
        p = await get(client, iri.removeprefix("/api/"))
        top = p.get("parent") or p  # zal -> kinoteatr
        PLACES[iri] = (top.get("shortName") or top.get("name") or "?", p.get("city") or "")
    return PLACES[iri]


async def showtimes(wish: str, day: date) -> str:
    now, d = agent.now_local(), day.isoformat()
    head = f"{day:%d.%m} ({agent.DAY_NAMES[day.weekday()]})"
    async with httpx.AsyncClient(timeout=30) as client:
        films = (await get(client, "videos", **{"shows.startDate[after]": d, "shows.startDate[before]": d,
                                                "itemsPerPage": 200}))["hydra:member"]
        if not films:
            return f"🎬 {head}: afisha.uz da seanslar hali e'lon qilinmagan"
        film = find(films, wish)
        if not film:
            listing = "\n".join(f"• {f['title']}" for f in sorted(films, key=lambda f: f["title"]))
            return (f"🎬 «{wish}» {head} kuni topilmadi. " if wish else f"🎬 {head} — ") + f"kinoteatrlarda:\n{listing}"
        shows = (await get(client, "video_shows", **{"video": film["@id"], "startDate[after]": d, "startDate[before]": d,
                                                     "order[startedAt]": "asc", "itemsPerPage": 200}))["hydra:member"]
        halls = dict(zip({s["place"] for s in shows},
                         await asyncio.gather(*(place(client, p) for p in {s["place"] for s in shows}))))
    by_cinema: dict[str, list[tuple[str, str]]] = {}
    for s in shows:
        at = datetime.fromisoformat(s["startedAt"]).replace(tzinfo=None)
        name, city = halls[s["place"]]
        if city != TASHKENT or at < now:  # o'tib ketgan seans kerak emas
            continue
        tags = " ".join(([] if s.get("format") in (None, "2D") else [s["format"]]) + (s.get("audioLanguages") or []))
        by_cinema.setdefault(name, []).append((f"{at:%H:%M}", tags))
    link = f"🎟 Chipta: https://www.afisha.uz/uz/movies/{film['slug']}#schedule"
    if not by_cinema:
        return f"🎬 {film['title']} — {head}: Toshkentda seans qolmagan yoki yo'q\n{link}"
    body = "\n\n".join(  # format/til hamma seansda bir xil bo'lsa oxirida bir marta yoziladi
        f"📍 {name}\n" + (", ".join(t for t, _ in times) + f" · {times[0][1]}".rstrip(" ·") if len({g for _, g in times}) == 1
                         else ", ".join(f"{t} ({g})" if g else t for t, g in times))
        for name, times in by_cinema.items())
    return f"🎬 {film['title']} — {head}\n\n{body}\n\n{link}"


async def handle_actions(result: dict) -> list[str]:
    out = []
    for act in result.get("actions") or []:
        if act.get("type") == "cinema":
            try:
                day = date.fromisoformat((act.get("due_at") or "")[:10])
            except ValueError:
                day = agent.now_local().date()
            try:
                out.append(await showtimes((act.get("text") or "").strip(), day))
            except Exception as e:
                log.exception("cinema")
                out.append(f"⚠ Kino: {str(e)[:200]}")
    return out
