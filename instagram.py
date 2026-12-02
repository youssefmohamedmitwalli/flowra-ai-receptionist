"""Instagram DMs (Instagram API with Instagram Login) — parse webhooks and send replies.

The webhook arrives on the same /webhook as WhatsApp with "object": "instagram".
entry.id is the business's Instagram account id, which tells us the client.
"""
import os
import time

import httpx

APP_SECRET = os.getenv("INSTAGRAM_APP_SECRET", "")
GRAPH_VERSION = os.getenv("GRAPH_API_VERSION", "v21.0")
API_HOST = os.getenv("INSTAGRAM_API_HOST", "graph.instagram.com")
MAX_LEN = 1000   # Instagram's limit per text message

# What we sent recently, so our own messages coming back as echoes don't count as a human reply
_sent_mids: dict = {}
_sent_texts: dict = {}


def _remember(mid, to, body):
    now = time.time()
    if mid:
        _sent_mids[mid] = now
    _sent_texts[(to, body.strip())] = now
    for d in (_sent_mids, _sent_texts):
        for k in [k for k, t in d.items() if now - t > 600]:
            d.pop(k, None)


def is_our_echo(mid, to, text):
    return mid in _sent_mids or (to, (text or "").strip()) in _sent_texts


def _text_of(m):
    if m.get("quick_reply", {}).get("payload") and m.get("text"):
        return m["text"]
    text = m.get("text", "")
    kinds = [a.get("type", "file") for a in m.get("attachments", [])]
    if kinds:
        names = {"image": "a photo", "video": "a video", "audio": "a voice note", "share": "a post",
                 "story_mention": "a story that mentions the business", "ig_reel": "a reel", "reel": "a reel"}
        what = ", ".join(names.get(k, k) for k in kinds)
        text = (text + "\n" if text else "") + f"[customer sent {what}]"
    if m.get("reply_to", {}).get("story"):
        text = "[replying to the business's Instagram story] " + text
    return text.strip()


def parse_incoming(payload: dict):
    """Yield (account_id, message_id, sender_id, text) for each customer message."""
    if payload.get("object") != "instagram":
        return
    for entry in payload.get("entry", []):
        account = str(entry.get("id", ""))
        for ev in entry.get("messaging", []):
            sender = str(ev.get("sender", {}).get("id", ""))
            if not sender or sender == account:
                continue
            if "postback" in ev:   # tapped an icebreaker / button
                pb = ev["postback"]
                yield account, pb.get("mid") or f"pb-{ev.get('timestamp')}", sender, pb.get("title", "")
                continue
            m = ev.get("message")
            if not m or m.get("is_echo") or m.get("is_deleted") or m.get("is_unsupported"):
                continue
            text = _text_of(m)
            if text:
                yield account, m.get("mid", ""), sender, text


def parse_echoes(payload: dict):
    """Yield (account_id, message_id, customer_id, text) for messages the business sent."""
    if payload.get("object") != "instagram":
        return
    for entry in payload.get("entry", []):
        account = str(entry.get("id", ""))
        for ev in entry.get("messaging", []):
            m = ev.get("message") or {}
            if m.get("is_echo"):
                yield account, m.get("mid", ""), str(ev.get("recipient", {}).get("id", "")), m.get("text", "")


def split_for_instagram(parts):
    """Keep each bubble under Instagram's length limit."""
    out = []
    for p in parts:
        while len(p) > MAX_LEN:
            cut = p.rfind(" ", 0, MAX_LEN)
            cut = cut if cut > 0 else MAX_LEN
            out.append(p[:cut].strip()); p = p[cut:].strip()
        if p:
            out.append(p)
    return out


def _url(creds):
    return f"https://{API_HOST}/{GRAPH_VERSION}/{creds.get('account_id')}/messages"


async def typing(to: str, creds: dict):
    """'Seen' + 'typing…' while the AI thinks. Ignored if not supported."""
    if not (creds.get("token") and creds.get("account_id")):
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            for action in ("mark_seen", "typing_on"):
                await client.post(_url(creds), headers={"Authorization": f"Bearer {creds['token']}"},
                                  json={"recipient": {"id": to}, "sender_action": action})
    except Exception as e:
        print("instagram typing failed", e)


async def send_text(to: str, body: str, creds: dict):
    if not (creds.get("token") and creds.get("account_id")):
        print(f"[instagram not configured] -> {to}: {body}")
        return
    body = body[:MAX_LEN]
    _remember(None, to, body)   # before sending: the echo can arrive before Meta's response
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(_url(creds), headers={"Authorization": f"Bearer {creds['token']}"},
                              json={"recipient": {"id": to}, "message": {"text": body}})
    if r.status_code >= 300:
        print("Instagram send error", r.status_code, r.text[:300])
        return
    _remember(r.json().get("message_id"), to, body)


async def username(user_id: str, creds: dict):
    """The customer's @username for owner alerts, or '' if Instagram won't say."""
    if not creds.get("token"):
        return ""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"https://{API_HOST}/{GRAPH_VERSION}/{user_id}",
                                 params={"fields": "username", "access_token": creds["token"]})
        return r.json().get("username", "") if r.status_code == 200 else ""
    except Exception:
        return ""
