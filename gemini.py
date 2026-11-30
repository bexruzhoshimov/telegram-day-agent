"""AI so'rovlari. Avval userning o'z kalitlari (Gemini → OpenAI → Claude → Groq), ular bo'lmasa yoki tugasa —
admin kalitlari kunlik limit bilan. Har provayderda bir nechta kalit: biri limitga yetsa keyingisi."""
import base64
import json
import logging
import os
import re
import time

import anthropic
import httpx

log = logging.getLogger("day-agent.ai")
API = "https://generativelanguage.googleapis.com/v1beta/models"
# Bepul tarifda har kalit+modelga kuniga ~20 so'rov: limit tugasa keyingisiga o'tadi
MODELS = os.environ.get(
    "GEMINI_MODELS", "gemini-3.6-flash,gemini-3.5-flash,gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3.8-flash"
).split(",")
OPENAI = ("https://api.openai.com/v1", os.environ.get("OPENAI_MODEL", "gpt-5.4-mini"), "gpt-4o-mini-transcribe")
GROQ = ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "whisper-large-v3-turbo")
CLAUDE_MODEL = "claude-opus-5-5"
ORDER = ("gemini", "openai", "claude", "groq")
BLOCKED: dict[tuple[str, str], float] = {}  # (model, kalit) -> qachongacha ishlatilmaydi
KEY_RES = {  # chatga tashlangan kalitni tanish
    "claude": re.compile(r"\bsk-ant-[\w-]{30,}"),
    "openai": re.compile(r"\bsk-(?!ant-)[\w-]{30,}"),
    "groq": re.compile(r"\bgsk_\w{30,}"),
    "gemini": re.compile(r"\b(?:AQ\.[\w-]{30,}|AIza[\w-]{30,})"),
}
ADD_KEY = "⚙️ Sozlamalar → 🔑 AI kalitlar"


async def gemini(parts: list, schema: dict | None = None, own_only: bool = False, first: str | None = None) -> str:
    """parts — Gemini formatida ({"text"} yoki {"inline_data"}); schema bo'lsa JSON matn qaytaradi.
    own_only — faqat userning o'z kalitlari (fon vazifalari admin limitini yemasin); first — shu provayder birinchi."""
    uid, errors = agent.UID.get(None), []
    if uid:
        res = await chain(keys_of(uid), parts, schema, errors, first)
        if res is not None:
            accounts.count_ai(uid, "own")
            return res
    admin_id = accounts.ADMIN_IDS[0] if accounts.ADMIN_IDS else None
    if admin_id and admin_id != uid and not own_only:
        if uid and accounts.used_ai(uid) >= accounts.ai_limit():
            raise RuntimeError(f"Bugungi bepul AI limiti ({accounts.ai_limit()} ta) tugadi. "
                               f"O'z kalitingizni qo'shing: {ADD_KEY} (Gemini kaliti bepul).")
        res = await chain(keys_of(admin_id), parts, schema, errors, first)
        if res is not None:
            if uid:
                accounts.count_ai(uid, "admin")
            return res
    if not errors:
        raise RuntimeError(f"AI kaliti yo'q. Qo'shing: {ADD_KEY}")
    raise RuntimeError("AI javob bermadi: " + " | ".join(errors[-3:]) + f"\nYangi kalit qo'shish: {ADD_KEY}")


def keys_of(uid: int) -> dict[str, list[str]]:
    return {p: [k for _, k in accounts.secrets(uid, p)] for p in ORDER}


async def chain(keys: dict, parts: list, schema, errors: list, first: str | None = None) -> str | None:
    mimes = [p["inline_data"]["mime_type"] for p in parts if "inline_data" in p]
    audio, image = any(not m.startswith("image/") for m in mimes), any(m.startswith("image/") for m in mimes)
    for provider in sorted(ORDER, key=lambda p: p != first):
        if not keys.get(provider) or (provider == "claude" and audio) or (provider == "groq" and image):
            continue  # Claude ovoz qabul qilmaydi, Groq (gpt-oss) rasm ko'rmaydi
        try:
            if provider == "gemini":
                return await ask_gemini(keys[provider], parts, schema)
            if provider == "claude":
                return await ask_claude(keys[provider], parts, schema)
            return await ask_openai(keys[provider], parts, schema, *(OPENAI if provider == "openai" else GROQ))
        except Exception as e:  # limit, yaroqsiz kalit, uzilish: keyingi provayderga
            log.warning("%s ishlamadi: %s", provider, str(e)[:200])
            errors.append(f"{provider}: {str(e)[:150]}")
    return None


async def ask_gemini(keys: list[str], parts: list, schema, timeout: float = 90, models: list[str] | None = None) -> str:
    payload: dict = {"contents": [{"role": "user", "parts": parts}]}
    if schema:
        payload["generationConfig"] = {"responseMimeType": "application/json", "responseSchema": schema,
                                       "temperature": 0.2, "maxOutputTokens": 65536}
    last, slow = "barcha kalit+model bloklangan", set()
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model, key in ((m, k) for m in (models or MODELS) for k in keys):
            if model in slow or BLOCKED.get((model, key), 0) > time.time():
                continue  # yaqinda limit/xato bergan juftlik: 1 soat o'tkazib yuboriladi
            try:
                resp = await client.post(f"{API}/{model}:generateContent", headers={"x-goog-api-key": key}, json=payload)
            except httpx.TransportError as e:  # timeout/uzilish: model band, boshqa kalit ham kutadi — keyingi modelga
                slow.add(model)
                last = f"{model} {type(e).__name__}"
                if len(slow) >= 2:
                    break
                continue
            if resp.status_code == 200:
                candidates = resp.json().get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"bo'sh javob: {resp.text[:200]}")
                return "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", []))
            if resp.status_code not in (400, 403, 404, 429, 503) or (resp.status_code == 400 and "API_KEY" not in resp.text):
                raise RuntimeError(f"{resp.status_code}: {' '.join(resp.text.split())[:200]}")  # so'rovning o'zida xato: boshqa kalit yordam bermaydi
            if resp.status_code == 503:  # model band (kalitga bog'liq emas): boshqa kalitlar ham 503 oladi — keyingi modelga
                slow.add(model)
            else:
                BLOCKED[(model, key)] = time.time() + 3600
            last = f"{model} {resp.status_code}"
            log.warning("%s (kalit ...%s): %s, keyingisiga o'tiladi", model, key[-4:], resp.status_code)
    raise RuntimeError(f"limit tugagan ({last})")


async def ask_openai(keys: list[str], parts: list, schema, base: str, model: str, stt: str) -> str:
    """OpenAI va Groq (bir xil API): rasm to'g'ridan-to'g'ri, ovoz avval matnga aylantiriladi."""
    last = "kalitlar 1 soatga bloklangan (yaroqsiz yoki limit/kredit tugagan)"
    async with httpx.AsyncClient(timeout=120) as client:
        for key in keys:
            if BLOCKED.get((base, key), 0) > time.time():
                continue  # yaqinda yaroqsiz/limit/kredit tugagan: 1 soat ishlatilmaydi
            head, content = {"Authorization": f"Bearer {key}"}, []
            try:
                for p in parts:
                    if "text" in p:
                        content.append({"type": "text", "text": p["text"]})
                        continue
                    mime, data = p["inline_data"]["mime_type"], p["inline_data"]["data"]
                    if mime.startswith("image/"):
                        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
                        continue
                    r = await client.post(f"{base}/audio/transcriptions", headers=head, data={"model": stt},
                                          files={"file": ("voice.ogg", base64.b64decode(data), mime)})
                    if r.status_code in (401, 403, 429):
                        BLOCKED[(base, key)] = time.time() + 3600
                    if r.status_code != 200:
                        raise RuntimeError(f"ovoz {r.status_code}: {' '.join(r.text.split())[:150]}")
                    content.append({"type": "text", "text": "Voice message transcript: " + r.json().get("text", "")})
                body: dict = {"model": model, "messages": [{"role": "user", "content": content}]}
                if schema:
                    body["response_format"] = {"type": "json_object"}
                    content.append({"type": "text", "text": "Answer with one JSON object matching this schema "
                                                            "(fill every required field): " + json.dumps(schema)})
                r = await client.post(f"{base}/chat/completions", headers=head, json=body)
                if r.status_code in (401, 403, 429):
                    BLOCKED[(base, key)] = time.time() + 3600
                if r.status_code != 200:
                    raise RuntimeError(f"{r.status_code}: {' '.join(r.text.split())[:150]}")
                return r.json()["choices"][0]["message"]["content"]
            except (RuntimeError, httpx.TransportError) as e:
                last = f"...{key[-4:]} {str(e)[:150] or type(e).__name__}"
                log.warning("%s: %s", base, last)
    raise RuntimeError(last)


def json_schema(s: dict) -> dict:
    """Gemini sxemasi (OBJECT, STRING...) -> JSON Schema: Claude structured outputs uchun."""
    out = {k: v for k, v in s.items() if k != "propertyOrdering"}
    out["type"] = s["type"].lower()
    if "properties" in s:
        out["properties"] = {k: json_schema(v) for k, v in s["properties"].items()}
        out["additionalProperties"] = False
    if "items" in s:
        out["items"] = json_schema(s["items"])
    return out


async def ask_claude(keys: list[str], parts: list, schema) -> str:
    content = [{"type": "text", "text": p["text"]} if "text" in p else
               {"type": "image", "source": {"type": "base64", "media_type": p["inline_data"]["mime_type"],
                                            "data": p["inline_data"]["data"]}} for p in parts]
    config: dict = {"effort": "low"}  # qisqa buyruqlarni tushunish: chuqur o'ylash shart emas, arzon va tez
    if schema:
        config["format"] = {"type": "json_schema", "schema": json_schema(schema)}
    last = ""
    for key in keys:
        client = anthropic.AsyncAnthropic(api_key=key, timeout=120, max_retries=1)
        try:
            msg = await client.beta.messages.create(
                model=CLAUDE_MODEL, max_tokens=16000, output_config=config,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",  # rad etilsa mos modelda qayta urinadi
                messages=[{"role": "user", "content": content}])
            if msg.stop_reason == "refusal":
                raise RuntimeError("so'rov rad etildi")
            return "".join(b.text for b in msg.content if b.type == "text")
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            last = f"...{key[-4:]} kalit yaroqsiz ({e.status_code})"
        except anthropic.RateLimitError:
            last = f"...{key[-4:]} limit"
        except anthropic.APIStatusError as e:
            last = f"...{key[-4:]} {e.status_code}: {str(e.message)[:120]}"
        except (anthropic.APIConnectionError, RuntimeError) as e:
            last = f"...{key[-4:]} {str(e)[:120]}"
        finally:
            await client.close()
        log.warning("claude: %s", last)
    raise RuntimeError(last)


async def check_key(provider: str, key: str) -> str:
    """Kalitni sinaydi: ishlasa "", aks holda sababi."""
    if provider == "claude":
        client = anthropic.AsyncAnthropic(api_key=key, timeout=20, max_retries=0)
        try:
            await client.models.list(limit=1)
            return ""
        except anthropic.APIStatusError as e:
            return f"{e.status_code}"
        except anthropic.APIConnectionError:
            return "ulanib bo'lmadi"
        finally:
            await client.close()
    url, head = {
        "gemini": (f"{API}?pageSize=1", {"x-goog-api-key": key}),
        "openai": (f"{OPENAI[0]}/models", {"Authorization": f"Bearer {key}"}),
        "groq": (f"{GROQ[0]}/models", {"Authorization": f"Bearer {key}"}),
    }[provider]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(url, headers=head)
    except httpx.TransportError as e:
        return type(e).__name__
    return "" if r.status_code == 200 else f"{r.status_code}"


async def add_keys(text: str) -> str:
    """Chatga tashlangan AI kalitlarni taniydi, sinaydi va userga saqlaydi. Kalit bo'lmasa bo'sh satr."""
    uid, lines = agent.UID.get(), []
    for provider, rx in KEY_RES.items():
        for key in dict.fromkeys(rx.findall(text or "")):
            if key in [k for _, k in accounts.secrets(uid, provider)]:
                lines.append(f"• {accounts.AI_NAMES[provider]} ...{key[-4:]}: oldin qo'shilgan")
                continue
            err = await check_key(provider, key)
            if err:
                lines.append(f"• {accounts.AI_NAMES[provider]} ...{key[-4:]}: yaroqsiz ({err})")
                continue
            accounts.add_secret(uid, provider, key)
            lines.append(f"• {accounts.AI_NAMES[provider]} ...{key[-4:]}: qo'shildi ✓")
    return "🔑 AI kalitlar:\n" + "\n".join(lines) if lines else ""


import accounts  # noqa: E402  (oxirida: aylanma import)
import agent  # noqa: E402
