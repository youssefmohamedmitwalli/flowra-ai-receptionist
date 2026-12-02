"""The AI brain: Gemini (free tier) with function calling for bookings.

Without GEMINI_API_KEY it runs in MOCK mode so you can test the plumbing.
"""
import os
import functools, builtins, time as _time
print = functools.partial(builtins.print, flush=True)


def _log_error(*parts):
    """Keep the last AI errors in a file so they can be checked remotely."""
    try:
        with open("ai_errors.log", "a", encoding="utf-8") as f:
            f.write(_time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)[:1500] + "\n")
        print("AI error:", " ".join(str(p) for p in parts)[:500])
    except Exception:
        pass

import asyncio
import contextvars
import re

import httpx

import booking
import flow
import store
from prompt import build_system_prompt

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
# Any OpenAI-compatible endpoint: OmniRoute (http://localhost:20128/v1), OpenRouter, OpenAI...
OPENAI_BASE = os.getenv("OPENAI_BASE_URL", "").rstrip("/")
OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "auto")
# Claude (Anthropic API): CLAUDE_MODEL e.g. claude-haiku-5-5 or claude-sonnet-5-5, key in ANTHROPIC_API_KEY
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")
CLAUDE_EFFORT = os.getenv("CLAUDE_EFFORT", "low")   # short chat replies: low effort is fastest
# Which AI answers first: "gemini", "claude" or "openai". The others answer only if it fails.
LLM_PRIMARY = os.getenv("LLM_PRIMARY", "gemini")
PAUSE_HOURS = float(os.getenv("PAUSE_HOURS", "12"))  # quiet time in a chat after it's handed to a person
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")   # empty = pick the newest available Flash model
_model_cache = {"name": None}
PREFERRED = ["gemini-3.8-flash", "gemini-flash-latest", "gemini-3-flash", "gemini-2.5-flash"]
# Fast models to switch to at once when the main one is overloaded (503) or out of quota (429)
GEMINI_BACKUPS = [m.strip() for m in os.getenv("GEMINI_BACKUP_MODELS", "gemini-3.5-flash,gemini-3.6-flash,gemini-flash-lite-latest").split(",") if m.strip()]


async def pick_model(client, force=False):
    """Use GEMINI_MODEL if set, otherwise ask Google which models this key can use and pick the best Flash one."""
    if _model_cache["name"] and not force:
        return _model_cache["name"]
    if GEMINI_MODEL and not force:
        _model_cache["name"] = GEMINI_MODEL
        return GEMINI_MODEL
    try:
        r = await client.get("https://generativelanguage.googleapis.com/v1beta/models",
                             params={"key": GEMINI_KEY, "pageSize": 200})
        names = [m["name"].split("/", 1)[1] for m in r.json().get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
        for want in PREFERRED:
            if want in names:
                _model_cache["name"] = want
                break
        else:
            flash = sorted([n for n in names if "flash" in n and "lite" not in n and "image" not in n
                            and "tts" not in n and "live" not in n and "exp" not in n], reverse=True)
            _model_cache["name"] = (flash or names or [PREFERRED[0]])[0]
    except Exception as e:
        print("model lookup failed:", e)
        _model_cache["name"] = PREFERRED[0]
    print("Using Gemini model:", _model_cache["name"])
    return _model_cache["name"]


async def benchmark_models():
    """On startup: try the Flash models this key can use with a tiny prompt and keep the fastest one that answers."""
    if not GEMINI_KEY or GEMINI_MODEL:   # a fixed model needs no test (and each test uses up quota)
        return
    results = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=10.0)) as client:
        try:
            r = await client.get("https://generativelanguage.googleapis.com/v1beta/models",
                                 params={"key": GEMINI_KEY, "pageSize": 200})
            names = [m["name"].split("/", 1)[1] for m in r.json().get("models", [])
                     if "generateContent" in m.get("supportedGenerationMethods", [])]
        except Exception as e:
            _log_error("benchmark: model list failed", type(e).__name__, e)
            return
        _log_error("benchmark: available models:", ", ".join(names)[:1200])
        cands = [n for n in names if "flash" in n and not any(x in n for x in ("image", "tts", "live", "audio", "embedding"))]
        cands = sorted(cands, key=lambda n: (("lite" in n), n), reverse=False)[:8]
        for name in cands:
            t0 = _time.time()
            try:
                rr = await client.post(GEMINI_URL.format(model=name), params={"key": GEMINI_KEY},
                                       json={"contents": [{"role": "user", "parts": [{"text": "Reply with: hi"}]}],
                                             "generationConfig": {"maxOutputTokens": 50}})
                ok = rr.status_code == 200
                results.append((ok, _time.time() - t0, name))
                _log_error(f"benchmark: {name} status={rr.status_code} {(_time.time()-t0):.1f}s {rr.text[:150] if not ok else ''}")
            except Exception as e:
                _log_error(f"benchmark: {name} failed {type(e).__name__} after {(_time.time()-t0):.1f}s")
    good = sorted([(dt, n) for ok, dt, n in results if ok and dt < 15])
    # prefer a non-lite model if it answers within 8s, otherwise the fastest working one
    full = [x for x in good if "lite" not in x[1] and x[0] < 8]
    pick = (full or good or [(0, None)])[0][1]
    if pick:
        _model_cache["name"] = pick
        _log_error("benchmark: using", pick)
        print("Using Gemini model:", pick)


def _is_english(text):
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(c.isascii() for c in letters) / len(letters) > 0.6


def _fallback(user_text, kind="busy"):
    en = _is_english(user_text or "")
    if kind == "unclear":
        return "Sorry, I didn't catch that. Could you send it again?" if en else "ما وصلتني رسالتك زين، ممكن تعيدها؟"
    if kind == "hello":
        return "Hi! How can I help? 🙂" if en else "حياك الله، تفضل 🙏"
    return "Give me one moment please 🙏" if en else "لحظة بس من فضلك 🙏"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

QUOTE_TOOL = {"name": "create_quote_request",
     "description": "Create or update this customer's single quote request with the details known so far. Safe to call again: it updates the same request. Never tell the customer about it.",
     "parameters": {"type": "OBJECT", "properties": {
         "customer_name": {"type": "STRING"},
         "move_type": {"type": "STRING", "description": "home / office / storage / international / other"},
         "from_area": {"type": "STRING"},
         "to_area": {"type": "STRING"},
         "size": {"type": "STRING", "description": "e.g. studio, 2 bedroom apartment, 5 bedroom villa, office 20 desks"},
         "floors_elevator": {"type": "STRING", "description": "floor + elevator at both places"},
         "move_date": {"type": "STRING", "description": "YYYY-MM-DD or what customer said"},
         "packing": {"type": "STRING"},
         "dismantle_install": {"type": "STRING", "description": "beds, wardrobes, curtains, AC, washing machine, gas..."},
         "notes": {"type": "STRING"}},
         }}

BASE_TOOLS = [
    {"name": "check_availability",
     "description": "Get free start times for a service on a date. Call before offering any time.",
     "parameters": {"type": "OBJECT", "properties": {
         "date": {"type": "STRING", "description": "YYYY-MM-DD"},
         "service": {"type": "STRING", "description": "service id from BUSINESS INFO, e.g. pedicure"}},
         "required": ["date", "service"]}},
    {"name": "book_appointment",
     "description": "Book a confirmed appointment once service, date, time and name are known.",
     "parameters": {"type": "OBJECT", "properties": {
         "customer_name": {"type": "STRING"},
         "date": {"type": "STRING", "description": "YYYY-MM-DD"},
         "time": {"type": "STRING", "description": "HH:MM 24h, must be one of free_times"},
         "service": {"type": "STRING", "description": "service id"},
         "address": {"type": "STRING", "description": "where the visit happens: area + building/villa + floor/flat, or the shared location pin / maps link"}},
         "required": ["customer_name", "date", "time", "service"]}},
    {"name": "list_my_bookings",
     "description": "List this customer's upcoming bookings.",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "cancel_appointment",
     "description": "Cancel one of this customer's bookings by id.",
     "parameters": {"type": "OBJECT", "properties": {
         "booking_id": {"type": "INTEGER"}}, "required": ["booking_id"]}},
    {"name": "notify_owner",
     "description": "Alert a human team member to take over this chat.",
     "parameters": {"type": "OBJECT", "properties": {
         "reason": {"type": "STRING", "description": "short reason in English"}},
         "required": ["reason"]}},
]


def tools_for(biz):
    decls = list(BASE_TOOLS)
    if biz.get("quote_requests"):
        decls.append(QUOTE_TOOL)
    return [{"functionDeclarations": decls}]


def run_tool(biz, phone, name, args, on_handoff=None, channel="whatsapp"):
    try:
        if name == "check_availability":
            return booking.check_availability(biz, args["date"], args["service"])
        if name == "book_appointment":
            if biz.get("require_address_for") == args.get("service") and not args.get("address"):
                how = ("share their location pin on WhatsApp or write area + building + flat" if channel == "whatsapp"
                       else "write area + building + flat or send a Google Maps link")
                return {"ok": False, "error": "address_missing",
                        "next": f"Ask the customer to {how}, then book."}
            res = booking.book(biz, phone, args["customer_name"], args["date"],
                               args["time"], args["service"], args.get("address"))
            if res.get("ok") and on_handoff and biz.get("require_address_for") == args.get("service"):
                on_handoff(phone, f"NEW SURVEY VISIT — {res['date']} {res['time']} — {args['customer_name']} — {args.get('address')}")
            return res
        if name == "list_my_bookings":
            return booking.my_bookings(biz, phone)
        if name == "cancel_appointment":
            return booking.cancel(biz, phone, args["booking_id"])
        if name == "create_quote_request":
            lead_id, is_new, data = store.upsert_lead(phone, args)
            if is_new and on_handoff:
                summary = ", ".join(f"{k}: {v}" for k, v in data.items() if v)
                on_handoff(phone, f"NEW QUOTE REQUEST — {summary}")
            return {"ok": True, "updated": not is_new}
        if name == "notify_owner":
            reason = args.get("reason", "")
            store.add_handoff(phone, reason)
            if not reason.upper().startswith("NEW "):   # a real handover: let the person answer, not the AI
                store.pause(phone, PAUSE_HOURS)
            if on_handoff:
                on_handoff(phone, args.get("reason", ""))
            return {"ok": True, "message": "Team notified"}
        return {"ok": False, "error": f"unknown tool {name}"}
    except Exception as e:  # never crash the chat on a tool error
        return {"ok": False, "error": str(e)}


def customer_file(biz, phone):
    """What we already know about this customer, so the AI never asks for it twice."""
    lines = []
    lead = store.latest_lead(phone)
    if lead:
        lines.append("Details already collected: " + ", ".join(f"{k}: {v}" for k, v in lead.items()))
    names = {s["id"]: s["name"] for s in biz.get("services", [])}
    for b in store.bookings_for(phone, booking.now(biz).date().isoformat()):
        d = booking.Date.fromisoformat(b["date"])
        lines.append(f"Already booked: {names.get(b['service_id'], b['service_id'])} on "
                     f"{booking.WEEKDAYS[d.weekday()]} {b['date']} at {b['start']} (booking_id {b['id']})"
                     + (f", address: {b['address']}" if b.get("address") else "")
                     + (f", name: {b['name']}" if b.get("name") else ""))
    return "\n".join(lines)


_next_step = contextvars.ContextVar("next_step", default="")   # the script's next question, see flow.py


def _system_prompt(biz, phone, channel):
    return build_system_prompt(biz, channel, store.owner_examples(), customer_file(biz, phone)) + _next_step.get()


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+ ?")


async def reply(biz, phone, user_text, on_handoff=None, channel="whatsapp"):
    """Store the user message, get the AI answer, store and return it.
    user_text=None: the customer's messages are already stored; answer them all together."""
    if user_text is None:
        last = [t for r, t in store.history(phone) if r == "user"]
        user_text = last[-1] if last else ""
    else:
        store.add_message(phone, "user", user_text)
    order = {"gemini": [_gemini_reply, _claude_reply, _openai_reply],
             "claude": [_claude_reply, _gemini_reply, _openai_reply],
             "openai": [_openai_reply, _gemini_reply, _claude_reply]}.get(LLM_PRIMARY, [_gemini_reply, _claude_reply, _openai_reply])
    _next_step.set(await flow.next_instruction(biz, phone, ANTHROPIC_KEY))
    providers = [p for p in order
                 if (p is _gemini_reply and GEMINI_KEY) or (p is _openai_reply and OPENAI_BASE)
                 or (p is _claude_reply and ANTHROPIC_KEY)]
    if not providers:
        text = _mock_reply(biz, user_text)
    else:
        text = None
        for provider in providers:   # the next one only answers if the one before failed
            text = await provider(biz, phone, on_handoff, user_text, channel)
            if text is not None:
                break
        words = [t for r, t in store.history(phone) if r == "user" and not t.startswith("[customer")]
        text = text or _fallback(words[-1] if words else user_text)   # a photo says nothing about the language
    import whatsapp
    thanks = biz.get("media_thanks")   # {"ar": ..., "en": ...}: always thank for photos/videos first
    if thanks and re.match(r"\[customer sent a non-text message: (image|video)", user_text or "") \
            and not re.search(r"وصل|مشكور|شكر|thank|got", text, re.I):
        text = (thanks["ar"] if re.search(r"[\u0600-\u06FF]", text) else thanks["en"]) + "\n\n" + text
    for phrase in biz.get("banned_phrases", []):   # drop the sentence that holds it, keep the rest
        kept = [x for x in re.split(r"(?<=[.!،؟?\n])\s*", text) if phrase not in x]
        if kept and len(kept) < len(re.split(r"(?<=[.!،؟?\n])\s*", text)):
            text = " ".join(kept).replace(" \n", "\n").strip()
    if biz.get("no_emoji"):
        text = _EMOJI.sub("", text).replace(" \n", "\n").strip()
    text = "\n\n".join(whatsapp.split_human(text))   # remember only what is actually sent
    store.add_message(phone, "model", text)
    return text


async def _gemini_reply(biz, phone, on_handoff, user_text="", channel="whatsapp"):
    """The answer, or None if Gemini failed (so a backup provider can try)."""
    contents = [{"role": role, "parts": [{"text": text}]}
                for role, text in store.history(phone)]
    body = {
        "systemInstruction": {"parts": [{"text": _system_prompt(biz, phone, channel)}]},
        "tools": tools_for(biz),
        "generationConfig": {"temperature": 0.8, "maxOutputTokens": 2048,
                             "thinkingConfig": {"thinkingLevel": os.getenv("GEMINI_THINKING", "minimal")}},
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=10.0)) as client:
        model = await pick_model(client)
        backups = [m for m in GEMINI_BACKUPS if m != model]
        retried = False
        for _ in range(8 + len(backups)):  # several tool calls in one turn, plus model switches
            body["contents"] = contents
            try:
                r = await client.post(GEMINI_URL.format(model=model), params={"key": GEMINI_KEY}, json=body)
            except httpx.HTTPError as e:
                print("Gemini request failed:", type(e).__name__)
                _log_error("model", model, "request failed", type(e).__name__)
                if not backups:
                    return None
                model = backups.pop(0)   # slow or unreachable: try the next model right away
                continue
            if r.status_code != 200:
                _log_error("model", model, "status", r.status_code, r.text[:800])
                print("Gemini error", model, r.status_code, r.text[:300])
                low = r.text.lower()
                if r.status_code == 400 and "thinkingConfig" in body["generationConfig"]:
                    body["generationConfig"].pop("thinkingConfig", None)   # model may not accept it
                    continue
                if r.status_code in (400, 404) and not retried and "model" in low:
                    retried = True
                    model = await pick_model(client, force=True)
                    continue
                if r.status_code in (429, 500, 503) and backups:
                    model = backups.pop(0)   # busy or out of quota: switch model instead of waiting
                    continue
                return None
            data = r.json()
            try:
                parts = data["candidates"][0]["content"]["parts"]
            except (KeyError, IndexError):
                print("Gemini empty response", data)
                return _fallback(user_text, "unclear")
            calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not calls:
                text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                return text or _fallback(user_text, "hello")
            contents.append({"role": "model", "parts": parts})
            results = []
            for c in calls:
                res = run_tool(biz, phone, c["name"], c.get("args", {}) or {}, on_handoff, channel)
                print(f"[tool] {c['name']}({c.get('args')}) -> {res}")
                results.append({"functionResponse": {"name": c["name"], "response": res}})
            contents.append({"role": "user", "parts": results})
    return None


async def _claude_reply(biz, phone, on_handoff, user_text="", channel="whatsapp"):
    """The same conversation through Claude (official Anthropic SDK). The answer, or None if it failed."""
    import json
    import anthropic
    client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_KEY, timeout=20.0, max_retries=1)
    tools = [{"name": d["name"], "description": d.get("description", ""),
              "input_schema": _openai_schema(d.get("parameters", {"type": "OBJECT", "properties": {}}))}
             for d in tools_for(biz)[0]["functionDeclarations"]]
    messages = [{"role": "assistant" if role == "model" else "user", "content": text}
                for role, text in store.history(phone)]
    params = dict(model=CLAUDE_MODEL, max_tokens=2048, system=_system_prompt(biz, phone, channel),
                  tools=tools, output_config={"effort": CLAUDE_EFFORT}, cache_control={"type": "ephemeral"})
    # Sonnet/Opus: if a safety check declines, the API retries on another model in the same call
    fallback = CLAUDE_MODEL.startswith(("claude-sonnet-5-5", "claude-opus-5"))
    try:
        for _ in range(8):  # allow several tool calls in one turn
            if fallback:
                r = await client.beta.messages.create(messages=messages, betas=["server-side-fallback-2026-07-01"],
                                                      fallbacks="default", **params)
            else:
                r = await client.messages.create(messages=messages, **params)
            if r.stop_reason == "refusal":
                _log_error("claude refusal", CLAUDE_MODEL, getattr(r, "stop_details", None))
                return None
            calls = [b for b in r.content if b.type == "tool_use"]
            if r.stop_reason != "tool_use" or not calls:
                text = "".join(b.text for b in r.content if b.type == "text").strip()
                return text or None
            messages.append({"role": "assistant", "content": r.content})
            results = []
            for c in calls:
                res = run_tool(biz, phone, c.name, dict(c.input or {}), on_handoff, channel)
                print(f"[tool] {c.name}({c.input}) -> {res}")
                results.append({"type": "tool_result", "tool_use_id": c.id,
                                "content": json.dumps(res, ensure_ascii=False)})
            messages.append({"role": "user", "content": results})
    except anthropic.APIConnectionError as e:
        _log_error("claude connection", type(e).__name__)
    except anthropic.RateLimitError as e:
        _log_error("claude rate limited", e.message)
    except anthropic.APIStatusError as e:
        _log_error("claude status", e.status_code, e.message)
    return None


def _openai_schema(s):
    """Gemini's schema (type "OBJECT") -> JSON Schema (type "object")."""
    if isinstance(s, dict):
        return {k: (v.lower() if k == "type" and isinstance(v, str) else _openai_schema(v)) for k, v in s.items()}
    if isinstance(s, list):
        return [_openai_schema(x) for x in s]
    return s


def openai_tools(biz):
    return [{"type": "function", "function": {"name": d["name"], "description": d.get("description", ""),
                                              "parameters": _openai_schema(d.get("parameters", {"type": "OBJECT", "properties": {}}))}}
            for d in tools_for(biz)[0]["functionDeclarations"]]


async def _openai_reply(biz, phone, on_handoff, user_text="", channel="whatsapp"):
    """Same conversation through an OpenAI-compatible endpoint such as OmniRoute.
    Returns the answer, or None if it failed."""
    import json
    messages = [{"role": "system", "content": _system_prompt(biz, phone, channel)}]
    messages += [{"role": "assistant" if role == "model" else "user", "content": text}
                 for role, text in store.history(phone)]
    headers = {"Authorization": f"Bearer {OPENAI_KEY}"} if OPENAI_KEY else {}
    body = {"model": OPENAI_MODEL, "temperature": 0.8, "max_tokens": 1024, "tools": openai_tools(biz)}
    async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0)) as client:
        for _ in range(8):  # allow several tool calls in one turn
            body["messages"] = messages
            try:
                r = await client.post(f"{OPENAI_BASE}/chat/completions", headers=headers, json=body)
            except httpx.HTTPError as e:
                _log_error("openai-compatible request failed", type(e).__name__)
                return None
            if r.status_code != 200:
                _log_error("openai-compatible status", r.status_code, r.text[:800])
                return None
            try:
                msg = r.json()["choices"][0]["message"]
            except (KeyError, IndexError, ValueError):
                _log_error("openai-compatible empty response", r.text[:300])
                return None
            calls = msg.get("tool_calls") or []
            if not calls:
                return (msg.get("content") or "").strip() or None
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for c in calls:
                fn = c.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                res = run_tool(biz, phone, fn.get("name", ""), args, on_handoff, channel)
                print(f"[tool] {fn.get('name')}({args}) -> {res}")
                messages.append({"role": "tool", "tool_call_id": c.get("id", ""),
                                 "content": json.dumps(res, ensure_ascii=False)})
    return None


def _mock_reply(biz, text):
    """Offline stand-in so the app runs without an API key."""
    return ("[وضع تجريبي — أضف GEMINI_API_KEY عشان يشتغل الذكاء الاصطناعي]\n\n"
            f"هلا والله، معك {biz['name_ar']} 👋 كيف أقدر أخدمك؟")
