"""YouTube: obunalardagi yangi videolardan qiziqishga (like'lar) va kayfiyatga qarab tavsiya. Faqat o'qish huquqi."""
import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx

import agent

log = logging.getLogger("day-agent.youtube")
CLIENT = agent.BASE / "google_client.json"  # OAuth ilova (umumiy); har userning tokeni o'z papkasida


def token_file():
    return agent.udir() / "google_token.json"

API = "https://www.googleapis.com/youtube/v3"
DIGEST_HOUR = 20
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}

INSTRUCTION = """
- youtube: the user asks what to watch on YouTube, wants video recommendations, or tells their mood and wants something
  to watch. text = their wish or mood in a few words ("yengil narsa", "python bo'yicha", "charchadim"), or "" if none."""


async def access_token(client: httpx.AsyncClient) -> str:
    tok, cfg = json.loads(token_file().read_text()), json.loads(CLIENT.read_text())["installed"]
    resp = await client.post("https://oauth2.googleapis.com/token", data={
        "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
        "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
    if resp.status_code != 200:
        raise RuntimeError(f"Google ruxsati yaroqsiz ({resp.status_code}): google_login.py ni qayta ishga tushiring")
    return resp.json()["access_token"]


async def api(client, token, path, **params) -> list[dict]:
    """Sahifalab o'qiydi (eng ko'pi 4 sahifa = 200 ta)."""
    items, page = [], None
    for _ in range(4):
        resp = await client.get(f"{API}/{path}", headers={"Authorization": f"Bearer {token}"},
                                params={**params, "maxResults": 50, **({"pageToken": page} if page else {})})
        if resp.status_code != 200:
            raise RuntimeError(f"YouTube API {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        items += data.get("items", [])
        page = data.get("nextPageToken")
        if not page:
            break
    return items


async def profile(client, token) -> dict:
    """Obunalar va like'lar; kuniga bir marta yangilanadi (API kvotasini tejash uchun)."""
    cached = json.loads(agent.get_meta("yt_profile") or "{}")
    if cached.get("day") == agent.now_local().date().isoformat():
        return cached
    subs = await api(client, token, "subscriptions", part="snippet", mine="true")
    liked = await api(client, token, "videos", part="snippet", myRating="like")
    cached = {
        "day": agent.now_local().date().isoformat(),
        "subs": {s["snippet"]["resourceId"]["channelId"]: s["snippet"]["title"] for s in subs},
        "liked": [f"{v['snippet']['title']} ({v['snippet']['channelTitle']})" for v in liked[:60]],
    }
    agent.set_meta("yt_profile", json.dumps(cached, ensure_ascii=False))
    return cached


async def new_videos(client, token, subs: dict, hours: int = 48) -> list[dict]:
    """Obuna kanallarning RSS lentasidan (kvota sarflamaydi) oxirgi videolar; Shorts tashlab yuboriladi."""
    cutoff, sem = datetime.now(timezone.utc) - timedelta(hours=hours), asyncio.Semaphore(15)

    async def feed(cid):
        async with sem:
            try:
                r = await client.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=15)
                return ET.fromstring(r.text).findall("a:entry", NS) if r.status_code == 200 else []
            except Exception:
                return []

    videos = {}
    for entries in await asyncio.gather(*(feed(cid) for cid in subs)):
        for e in entries:
            published = datetime.fromisoformat(e.findtext("a:published", namespaces=NS))
            if published >= cutoff:
                vid = e.findtext("yt:videoId", namespaces=NS)
                videos[vid] = {"id": vid, "title": e.findtext("a:title", namespaces=NS),
                               "channel": e.findtext("a:author/a:name", namespaces=NS)}
    ids = list(videos)[:150]
    for i in range(0, len(ids), 50):  # davomiylik: 90 soniyadan qisqasi (Shorts) kerak emas
        for v in await api(client, token, "videos", part="contentDetails", id=",".join(ids[i:i + 50])):
            # duration ba'zan bo'lmaydi (masalan hali boshlanmagan efir): bunday video ro'yxatdan chiqadi
            m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", v["contentDetails"].get("duration", ""))
            h, mi, s = (int(x or 0) for x in m.groups()) if m else (0, 0, 0)
            videos[v["id"]]["min"] = h * 60 + mi + (1 if s else 0)
            if h * 3600 + mi * 60 + s < 90:
                videos.pop(v["id"])
    return [v for v in videos.values() if "min" in v]


async def recommend(wish: str = "") -> str:
    if not token_file().exists():
        return "⚠ YouTube ulanmagan (google_login.py)"
    async with httpx.AsyncClient(timeout=30) as client:
        token = await access_token(client)
        prof = await profile(client, token)
        videos = await new_videos(client, token, prof["subs"])
    if not videos:
        return "📺 Obunalaringizda oxirgi 2 kunda yangi video yo'q"
    listing = "\n".join(f"{i}. {v['title']} — {v['channel']} ({v['min']} daq)" for i, v in enumerate(videos))
    now = agent.now_local()
    answer = await agent.gemini([{"text": f"""Pick the 3-5 best YouTube videos for this person to watch now.
Their interests, from videos the user liked: {'; '.join(prof['liked'][:40])}
Their wish or mood right now: {wish or '(not said)'}. Local time: {now:%H:%M}, {agent.DAY_NAMES[now.weekday()]}.
New videos from their subscriptions (number. title — channel (minutes)):
{listing}
Answer in Uzbek, plain text without markdown. One line per pick, exactly in this form:
<number> | <one short reason why it fits them or their mood>
Prefer variety; if the user is tired pick lighter and shorter ones; if the user wants to study pick educational ones."""}])
    lines = []
    for m in re.finditer(r"^\s*(\d+)\s*\|\s*(.+)$", answer, re.M):
        if int(m[1]) < len(videos):
            v = videos[int(m[1])]
            lines.append(f"▶️ {v['title']} — {v['channel']} ({v['min']} daq)\n{m[2].strip()}\nhttps://youtu.be/{v['id']}")
    return "📺 Sizga mos videolar:\n\n" + "\n\n".join(lines[:5]) if lines else "📺 Mos video tanlab bo'lmadi"


async def handle_actions(result: dict) -> list[str]:
    out = []
    for act in result.get("actions") or []:
        if act.get("type") == "youtube":
            try:
                out.append(await recommend((act.get("text") or "").strip()))
            except Exception as e:
                log.exception("youtube")
                out.append(f"⚠ YouTube: {str(e)[:200]}")
    return out


async def tick(context, now: datetime, owner_id: int):
    if token_file().exists() and now.hour == DIGEST_HOUR and agent.get_meta("yt_digest") != now.date().isoformat():
        agent.set_meta("yt_digest", now.date().isoformat())
        await agent.send(context.bot, owner_id, await recommend())
