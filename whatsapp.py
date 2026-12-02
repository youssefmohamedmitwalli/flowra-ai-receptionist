"""WhatsApp Cloud API (Meta) — parse incoming webhooks and send replies.

TOKEN / PHONE_NUMBER_ID are the server's own number; each client passes its own `creds`."""
import hashlib
import hmac
import os

import asyncio

import httpx

TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")
GRAPH_VERSION = os.getenv("GRAPH_API_VERSION", "v21.0")
D360_BASE = os.getenv("D360_BASE_URL", "https://waba-v2.360dialog.io")


def valid_signature(raw_body: bytes, header: str, secrets=None) -> bool:
    """Checks Meta's X-Hub-Signature-256 against any of the app secrets.
    Skipped if no app secret is configured."""
    secrets = [s for s in (secrets if secrets is not None else [APP_SECRET]) if s]
    if not secrets:
        return True
    if not header or not header.startswith("sha256="):
        return False
    return any(hmac.compare_digest(hmac.new(s.encode(), raw_body, hashlib.sha256).hexdigest(), header[7:])
               for s in secrets)


def _endpoint(creds):
    """(messages URL, auth headers) for a client's number, or None if it isn't set up.

    Meta Cloud API: {phone_number_id, token}. 360dialog (coexistence): {provider: "360dialog", api_key}.
    Without creds it is the server's own number from .env."""
    creds = creds or {}
    if creds.get("provider") == "360dialog":
        key = creds.get("api_key", "")
        return (f"{D360_BASE}/messages", {"D360-API-KEY": key}) if key else None
    number_id, token = creds.get("phone_number_id") or PHONE_NUMBER_ID, creds.get("token") or TOKEN
    if not (number_id and token):
        return None
    return f"https://graph.facebook.com/{GRAPH_VERSION}/{number_id}/messages", {"Authorization": f"Bearer {token}"}


def parse_incoming(payload: dict):
    """Yield (phone_number_id, message_id, from_phone, text, contact_name) for each message.
    phone_number_id is the business number that received it, which tells us the client."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            number_id = value.get("metadata", {}).get("phone_number_id", "")
            names = {c.get("wa_id"): c.get("profile", {}).get("name")
                     for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                if m.get("type") in ("revoke", "reaction", "ephemeral", "system", "unsupported"):
                    continue   # a deleted message, an emoji reaction...: nothing to answer
                if m.get("type") == "text":
                    text = m["text"]["body"]
                elif m.get("type") == "interactive":
                    i = m["interactive"]
                    text = (i.get("button_reply") or i.get("list_reply") or {}).get("title", "")
                elif m.get("type") == "location":
                    loc = m["location"]
                    lat, lng = loc.get("latitude"), loc.get("longitude")
                    label = " - ".join(x for x in (loc.get("name"), loc.get("address")) if x)
                    text = (f"[customer shared their location pin: https://maps.google.com/?q={lat},{lng}"
                            + (f" ({label})" if label else "") + "]")
                else:
                    text = "[customer sent a non-text message: %s]" % m.get("type")
                yield number_id, m["id"], m["from"], text, names.get(m["from"])


def parse_contacts(payload):
    """(phone, name, action) for each contact in the owner's WhatsApp Business app, from the
    coexistence `smb_app_state_sync` webhook (sent after onboarding and when he adds/edits/removes one).
    Searched anywhere in the payload, since Meta and 360dialog wrap it differently."""
    out, stack = [], [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for item in node.get("state_sync", []) if isinstance(node.get("state_sync"), list) else []:
                c = item.get("contact") or {}
                if c.get("phone_number"):
                    out.append(("".join(ch for ch in c["phone_number"] if ch.isdigit()),
                                c.get("full_name") or c.get("first_name") or "", item.get("action", "add")))
            stack.extend(v for k, v in node.items() if k != "state_sync")
        elif isinstance(node, list):
            stack.extend(node)
    return out


def parse_owner_replies(payload: dict):
    """(phone_number_id, customer, text) for each message the business sent by hand from the
    WhatsApp Business app. Meta sends these as `smb_message_echoes` when the number uses coexistence.
    text is "" for photos, voice notes and other non-text messages."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            number_id = value.get("metadata", {}).get("phone_number_id", "")
            for m in value.get("message_echoes", []):
                if m.get("to"):
                    out.append((number_id, m["to"], (m.get("text") or {}).get("body", "")))
    return out


AUTO_MESSAGES = ("thank you for contacting", "please let us know how we can help", "شكرا لتواصلك", "شكراً لتواصلك",
                 "we're away", "we are away", "سنرد عليك", "خارج أوقات العمل")


def is_auto_message(text, biz=None):
    """The WhatsApp Business app's automatic greeting/away messages come back as echoes too:
    they are not the owner typing, so they must not pause the AI or be learned."""
    t = (text or "").lower()
    return any(p.lower() in t for p in AUTO_MESSAGES + tuple((biz or {}).get("auto_messages", [])))


def split_human(text: str):
    """Blank lines = separate WhatsApp bubbles, like a person sending 2-3 short messages.
    A person asks one thing and waits, so the reply stops after its first question."""
    parts = [p.strip() for p in text.split("\n\n") if p.strip()] or [text.strip()]
    out = []
    for p in parts[:3]:
        cut = min((i for i in (p.find("?"), p.find("؟")) if i >= 0), default=-1)
        if cut >= 0:   # keep the first question, drop anything asked after it
            out.append(p[:cut + 1].strip())
            break
        out.append(p)
    return out


def typing_delay(text: str) -> float:
    """Roughly how long a fast typist takes, capped so customers don't wait."""
    return min(0.6 + len(text) / 60.0, 2.0)


async def mark_read_typing(message_id: str, creds=None):
    """Blue ticks + 'typing…' while the AI thinks. Ignored if not supported."""
    ep = _endpoint(creds)
    if not (ep and message_id):
        return
    url, headers = ep
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, headers=headers, json={
                "messaging_product": "whatsapp", "status": "read", "message_id": message_id,
                "typing_indicator": {"type": "text"}})
    except Exception as e:
        print("typing indicator failed", e)


async def send_text(to: str, body: str, creds=None):
    ep = _endpoint(creds)
    if not ep:
        print(f"[whatsapp not configured] -> {to}: {body}")
        return
    url, headers = ep
    async with httpx.AsyncClient(timeout=20) as client:
        for wait in (1.5, 3, 0):   # 429 = too fast for one number: wait and send again
            r = await client.post(url, headers=headers, json={
                "messaging_product": "whatsapp", "to": to, "type": "text",
                "text": {"preview_url": True, "body": body[:4000]}})
            if r.status_code != 429 or not wait:
                break
            await asyncio.sleep(wait)
        if r.status_code >= 300:
            print("WhatsApp send error", r.status_code, r.text[:300])


async def set_360dialog_webhook(api_key: str, url: str, secret: str):
    """Point a 360dialog number's webhook at our server, with the secret header we check."""
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{D360_BASE}/v1/configs/webhook", headers={"D360-API-KEY": api_key},
                              json={"url": url, "headers": {"X-Flowra-Key": secret}})
    return r.status_code, r.text[:500]
