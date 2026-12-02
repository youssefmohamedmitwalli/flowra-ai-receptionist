"""Gulf Arabic AI receptionist — WhatsApp + Instagram webhook + browser demo.

One server answers for every client in tenants.json (see tenants.py).
Run:  uvicorn app:app --reload   then open http://localhost:8000/chat
"""
from dotenv import load_dotenv

load_dotenv("/etc/secrets/.env")  # on Render: the .env uploaded as a Secret File
load_dotenv()  # must run before the modules below read env vars

import asyncio  # noqa: E402
import os  # noqa: E402

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse  # noqa: E402

import booking  # noqa: E402
import instagram  # noqa: E402
import llm  # noqa: E402
import report  # noqa: E402
import store  # noqa: E402
import tenants  # noqa: E402
import whatsapp  # noqa: E402

VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "change-me")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")          # Flowra's master key: every client's /chat and /admin
PAUSE_HOURS = float(os.getenv("PAUSE_HOURS", "12"))  # AI stays quiet this long after a human reply

app = FastAPI(title="AI Receptionist")


@app.on_event("startup")
async def _pick_fast_model():
    asyncio.get_running_loop().create_task(llm.benchmark_models())
    asyncio.get_running_loop().create_task(report.loop())
tenants.load()
for _t in tenants.all_tenants():
    with store.use(_t.db_path):
        pass  # creates each client's database


PUBLIC_DEMO = os.getenv("PUBLIC_DEMO", "") == "1"   # anyone can use /chat; /admin stays protected
_hits = {}


def _tenant(request: Request):
    """The client named by ?tenant=, or the first one."""
    tid = request.query_params.get("tenant")
    t = tenants.get(tid) if tid else tenants.default()
    if not t:
        raise HTTPException(404, "unknown tenant")
    return t


def _check_key(request: Request, tenant=None, demo_ok=False):
    if demo_ok and PUBLIC_DEMO:
        return
    allowed = {k for k in (ADMIN_KEY, tenant.admin_key if tenant else "") if k}
    if allowed and request.query_params.get("key") not in allowed:
        raise HTTPException(403, "add ?key=YOUR_ADMIN_KEY")


def _rate_limit(request: Request, user: str, per_hour=40):
    """Stops one visitor from burning the AI quota in public demo mode."""
    import time
    if not PUBLIC_DEMO:
        return
    now = time.time()
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    for k in (ip, user):
        q = [t for t in _hits.get(k, []) if now - t < 3600]
        if len(q) >= per_hour:
            raise HTTPException(429, "Too many messages, try again later")
        q.append(now); _hits[k] = q


def _alert_text(who, reason, channel="whatsapp"):
    where = "WhatsApp" if channel == "whatsapp" else "Instagram"
    if reason.startswith("NEW "):
        return f"🔔 {reason}\nCustomer: {who} ({where})"
    return (f"🔔 Customer needs a human\nCustomer: {who} ({where})\nReason: {reason}\n"
            f"Reply to them directly on {where}.")


def _alert_owner(tenant, who, reason, channel="whatsapp"):
    """WhatsApp the client's owner from the client's own number (or Flowra's if it has none)."""
    if tenant.owner_whatsapp:
        creds = tenant.whatsapp if (tenant.whatsapp.get("token") or tenant.whatsapp.get("api_key")) else None
        asyncio.get_running_loop().create_task(
            whatsapp.send_text(tenant.owner_whatsapp, _alert_text(who, reason, channel), creds))


@app.get("/health")
def health_json():
    return {"ok": True}


SITE_DIR = os.path.join(os.path.dirname(__file__), "static", "site")


@app.get("/")
def home():
    index = os.path.join(SITE_DIR, "index.html")
    if os.path.exists(index):
        return FileResponse(index)
    return {"ok": True, "business": tenants.default().biz["name"]}


@app.get("/info")
def health(request: Request):
    t = _tenant(request)
    ai = {"claude": llm.CLAUDE_MODEL if llm.ANTHROPIC_KEY else "",
          "gemini": "gemini" if llm.GEMINI_KEY else "", "openai": llm.OPENAI_MODEL if llm.OPENAI_BASE else ""}
    return {"ok": True, "business": t.biz["name"], "ai": ai.get(llm.LLM_PRIMARY) or ai["gemini"] or "mock",
            "clients": len(tenants.all_tenants())}


@app.get("/{name}.{ext}")
def site_file(name: str, ext: str):
    if ext not in ("mp4", "jpg", "png", "svg", "ico") or "/" in name or ".." in name:
        raise HTTPException(404)
    path = os.path.join(SITE_DIR, f"{name}.{ext}")
    if not os.path.exists(path):
        raise HTTPException(404)
    return FileResponse(path)


# ---------------- Meta webhook (WhatsApp + Instagram) ----------------
@app.get("/webhook")
def verify(request: Request):
    p = request.query_params
    if p.get("hub.mode") == "subscribe" and p.get("hub.verify_token") == VERIFY_TOKEN:
        return PlainTextResponse(p.get("hub.challenge", ""))
    raise HTTPException(403, "verification failed")


@app.post("/webhook")
async def incoming(request: Request, tasks: BackgroundTasks):
    raw = await request.body()
    if not whatsapp.valid_signature(raw, request.headers.get("x-hub-signature-256", ""),
                                    [whatsapp.APP_SECRET, instagram.APP_SECRET]):
        raise HTTPException(401, "bad signature")
    payload = await request.json()
    if payload.get("object") == "instagram":
        _incoming_instagram(payload, tasks)
    else:
        _incoming_whatsapp(payload, tasks)
    return {"ok": True}  # answer Meta fast; reply in the background


@app.post("/webhook/360/{tenant_id}")
async def incoming_360dialog(tenant_id: str, request: Request, tasks: BackgroundTasks):
    """A client on 360dialog (coexistence). The address names the client and the secret header,
    which we set when we point their webhook here, proves it's 360dialog calling."""
    import hmac
    t = tenants.get(tenant_id)
    secret = (t.whatsapp.get("webhook_secret", "") if t else "")
    if not (t and t.whatsapp.get("provider") == "360dialog" and secret
            and hmac.compare_digest(request.headers.get("x-flowra-key", ""), secret)):
        raise HTTPException(401, "bad webhook key")
    _incoming_whatsapp(await request.json(), tasks, tenant=t)
    return {"ok": True}


def _incoming_whatsapp(payload, tasks, tenant=None):
    """tenant: set when the address already says which client this is (360dialog)."""
    contacts = whatsapp.parse_contacts(payload)
    if contacts and tenant:   # the owner's saved contacts: the AI never answers them, he does
        with store.use(tenant.db_path):
            for phone, name, action in contacts:
                store.set_kv("contact:" + phone, "" if action == "remove" else (name or "saved"))
        print(f"contacts synced for {tenant.id}: {len(contacts)}")
    for number_id, phone, text in whatsapp.parse_owner_replies(payload):
        t = tenant or tenants.by_whatsapp(number_id)
        if t and whatsapp.is_auto_message(text, t.biz):
            continue   # the Business app's own greeting/away message, not the owner typing
        if t:
            with store.use(t.db_path):
                store.pause(phone, PAUSE_HOURS)
                store.set_kv("owner_chat:" + phone, "1")   # he talks to this person himself: the AI stays out for good
                store.learn_owner_reply(phone, text)
    for number_id, msg_id, phone, text, _name in whatsapp.parse_incoming(payload):
        t = tenant or tenants.by_whatsapp(number_id)
        if not t:
            print("WhatsApp message for unknown number id", number_id)
            continue
        with store.use(t.db_path):
            if store.seen_before(msg_id):
                continue
            if not ai_should_answer(t, phone):
                store.add_message(phone, "user", text)   # keep context for later
                continue
        tasks.add_task(_handle_whatsapp, t, phone, text, msg_id)


def _incoming_instagram(payload, tasks):
    for account, mid, customer, text in instagram.parse_echoes(payload):
        t = tenants.by_instagram(account)
        if t and customer and not instagram.is_our_echo(mid, customer, text):
            with store.use(t.db_path):   # a person replied from the Instagram inbox
                store.pause("ig:" + customer, PAUSE_HOURS)
                store.learn_owner_reply("ig:" + customer, text)
    for account, mid, sender, text in instagram.parse_incoming(payload):
        t = tenants.by_instagram(account)
        if not t:
            print("Instagram message for unknown account", account)
            continue
        key = "ig:" + sender
        with store.use(t.db_path):
            if mid and store.seen_before("ig:" + mid):
                continue
            if not ai_should_answer(t, key):
                store.add_message(key, "user", text)
                continue
        tasks.add_task(_handle_instagram, t, sender, text)


def within_working_hours(biz, now=None):
    hours = biz.get("staff_hours") or biz.get("hours", {})
    now = now or booking.now(biz)
    day = hours.get(booking.WEEKDAYS[now.weekday()])
    if not day:
        return False
    m = now.hour * 60 + now.minute
    h1, m1 = map(int, day[0].split(":")); h2, m2 = map(int, day[1].split(":"))
    return h1 * 60 + m1 <= m < h2 * 60 + m2


def ai_should_answer(tenant, customer, now=None):
    """Call inside store.use(tenant.db_path)."""
    if store.is_paused(customer) or store.get_kv("ai_off") == "1" or store.get_kv("ignore:" + customer) == "1" \
            or store.get_kv("contact:" + customer) or store.owner_talked(customer):
        return False
    if tenant.ai_mode == "after_hours" and within_working_hours(tenant.biz, now):
        return False
    return True


REPLY_WAIT = float(os.getenv("REPLY_WAIT", "2"))  # seconds to wait for more messages before answering
_newest = {}   # (client, customer) -> number of their newest message
_locks = {}


async def _newest_after_wait(key, extra=0):
    """People often send 2-3 messages in a row. Wait a moment: only the task for the newest
    message answers, and it answers all of them together (one at a time per customer).
    extra: photos come in a series, so wait a bit longer after one."""
    _newest[key] = n = _newest.get(key, 0) + 1
    await asyncio.sleep(REPLY_WAIT + extra)
    return _newest.get(key) == n


def _unanswered(user):
    """True when the customer's last message has no reply after it yet."""
    h = store.history(user)
    return bool(h) and h[-1][0] == "user"


async def _handle_whatsapp(t, phone, text, msg_id=None):
    with store.use(t.db_path):
        store.add_message(phone, "user", text)
    await whatsapp.mark_read_typing(msg_id, t.whatsapp)
    key = (t.id, phone)
    if not await _newest_after_wait(key, extra=4 if text.startswith("[customer sent") else 0):
        return   # a newer message from this customer will answer this one too
    async with _locks.setdefault(key, asyncio.Lock()):
        with store.use(t.db_path):
            if not _unanswered(phone):
                return   # an earlier reply already answered everything
            answer = await llm.reply(t.biz, phone, None,
                                     on_handoff=lambda p, r: _alert_owner(t, "+" + p, r))
        if not answer:
            return   # a personal chat (friend, family, staff): the AI stays out of it
        for i, part in enumerate(whatsapp.split_human(answer)):
            if i:  # pause between bubbles like a person typing the next one
                await whatsapp.mark_read_typing(msg_id, t.whatsapp)
                await asyncio.sleep(whatsapp.typing_delay(part))
            await whatsapp.send_text(phone, part, t.whatsapp)


async def _handle_instagram(t, sender, text):
    with store.use(t.db_path):
        store.add_message("ig:" + sender, "user", text)
    await instagram.typing(sender, t.instagram)
    key = (t.id, "ig:" + sender)
    if not await _newest_after_wait(key):
        return
    handoffs = []
    async with _locks.setdefault(key, asyncio.Lock()):
        with store.use(t.db_path):
            answer = await llm.reply(t.biz, "ig:" + sender, None, channel="instagram",
                                     on_handoff=lambda _p, r: handoffs.append(r))
    if handoffs:
        name = await instagram.username(sender, t.instagram)
        who = f"@{name}" if name else f"Instagram user {sender}"
        for r in handoffs:
            _alert_owner(t, who, r, "instagram")
    for i, part in enumerate(instagram.split_for_instagram(whatsapp.split_human(answer))):
        if i:
            await instagram.typing(sender, t.instagram)
            await asyncio.sleep(whatsapp.typing_delay(part))
        await instagram.send_text(sender, part, t.instagram)


# ---------------- QR bridge (no Facebook account needed) ----------------
BRIDGE_KEY = os.getenv("BRIDGE_KEY", "")
BRIDGE_TENANT = os.getenv("BRIDGE_TENANT", "")   # which client the QR-linked phone belongs to


def _bridge_tenant():
    return tenants.get(BRIDGE_TENANT) if BRIDGE_TENANT else tenants.default()


def _bridge_auth(request: Request):
    if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "local only")
    if BRIDGE_KEY and request.headers.get("x-bridge-key") != BRIDGE_KEY:
        raise HTTPException(403, "bad bridge key")


@app.post("/api/wa")
async def bridge_message(request: Request):
    """Called by bridge.js (WhatsApp linked by QR). Localhost only."""
    _bridge_auth(request)
    t = _bridge_tenant()
    data = await request.json()
    msg_id, phone, text = str(data.get("id", "")), str(data.get("from", "")), str(data.get("text", ""))[:2000]
    with store.use(t.db_path):
        if not phone or not text or (msg_id and store.seen_before("qr:" + msg_id)):
            return {"parts": [], "alerts": []}
        if not ai_should_answer(t, phone):
            store.add_message(phone, "user", text)
            return {"parts": [], "alerts": []}
        alerts = []
        try:
            answer = await llm.reply(t.biz, phone, text, on_handoff=lambda p, r: alerts.append(
                {"to": t.owner_whatsapp, "text": _alert_text("+" + p, r)}))
        except Exception as e:  # never leave the customer without a reply
            print("assistant error:", type(e).__name__, e)
            answer = llm._fallback(text)
    return {"parts": whatsapp.split_human(answer),
            "alerts": [a for a in alerts if a["to"]]}


@app.post("/api/wa/pause")
async def bridge_pause(request: Request):
    _bridge_auth(request)
    to = str((await request.json()).get("to", ""))
    if to:
        with store.use(_bridge_tenant().db_path):
            store.pause(to, PAUSE_HOURS)
    return {"ok": True}


# ---------------- Browser demo (no WhatsApp needed) ----------------
@app.get("/chat")
def chat_page(request: Request):
    _check_key(request, _tenant(request), demo_ok=True)
    return FileResponse(os.path.join(os.path.dirname(__file__), "static", "chat.html"))


@app.post("/api/chat")
async def chat_api(request: Request):
    t = _tenant(request)
    _check_key(request, t, demo_ok=True)
    data = await request.json()
    user = "demo-" + str(data.get("user", "1"))[:30]
    channel = "instagram" if data.get("channel") == "instagram" else "whatsapp"
    with store.use(t.db_path):
        if data.get("reset"):
            store.reset_user(user)
            return {"reply": ""}
        _rate_limit(request, user)
        answer = await llm.reply(t.biz, user, str(data.get("text", ""))[:1000], channel=channel)
    return {"reply": answer, "parts": whatsapp.split_human(answer)}


@app.get("/api/bookings")
def bookings_api(request: Request):
    t = _tenant(request)
    _check_key(request, t, demo_ok=True)
    with store.use(t.db_path):
        data = {"bookings": store.all_bookings(), "handoffs": store.all_handoffs(), "leads": store.all_leads()}
    if PUBLIC_DEMO and request.query_params.get("key") not in {k for k in (ADMIN_KEY, t.admin_key) if k}:
        # a public visitor only sees what their own demo chat created
        me = "demo-" + request.query_params.get("user", "")[:30]
        data = {k: [r for r in v if r.get("phone") == me] for k, v in data.items()}
    return data


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    t = _tenant(request)
    _check_key(request, t)
    from html import escape as e
    biz = t.biz
    names = {s["id"]: s["name"] for s in biz["services"]}
    with store.use(t.db_path):
        bookings = store.all_bookings()
        learned = store.owner_examples(30)
    rows = "".join(
        f"<tr><td>{b['id']}</td><td>{e(b['date'])}</td><td>{e(b['start'])}–{e(b['end'])}</td>"
        f"<td>{e(names.get(b['service_id'], b['service_id']))}</td><td>{e(b['name'] or '')}</td>"
        f"<td>{e(b['phone'])}</td><td>{e(b.get('address') or '')}</td><td>{e(b['status'])}</td></tr>" for b in bookings)
    learned_rows = "".join(f"<tr><td dir=auto>{e(c)}</td><td dir=auto>{e(o)}</td></tr>" for c, o in reversed(learned)) \
        or "<tr><td colspan=2>Nothing yet: it learns as soon as the owner replies to a customer by hand.</td></tr>"
    others = ""
    if request.query_params.get("key") == ADMIN_KEY and len(tenants.all_tenants()) > 1:
        others = " · ".join(f"<a href='?tenant={x.id}&key={e(ADMIN_KEY)}'>{e(x.biz['name'])}</a>"
                            for x in tenants.all_tenants())
        others = f"<p>{others}</p>"
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Bookings</title><style>body{{font-family:system-ui;margin:16px}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #ddd;padding:6px;text-align:left;font-size:14px}}</style>
{others}<h2>{e(biz['name'])} — bookings</h2><table><tr><th>#</th><th>Date</th><th>Time</th><th>Service</th>
<th>Name</th><th>Phone</th><th>Address</th><th>Status</th></tr>{rows}</table>
<h2 style="margin-top:32px">What the AI learned from the owner</h2>
<p style="color:#555">The owner's own recent replies. The AI copies their style (never their prices or promises).</p>
<table><tr><th>Customer said</th><th>Owner replied</th></tr>{learned_rows}</table>"""


@app.get("/admin/daily-email", response_class=HTMLResponse)
def daily_email_preview(request: Request):
    """Preview today's end-of-day email; add &send=1 to send it now."""
    t = _tenant(request)
    _check_key(request, t)
    subject, text, html = report.build(t)
    sent = ""
    if request.query_params.get("send") == "1":
        ok = report.send(t.daily_email.get("to", ""), subject, text, html)
        sent = "<p><b>Sent.</b></p>" if ok else "<p><b>Not sent: set daily_email.to and SMTP_* first.</b></p>"
    return f"<!doctype html><meta charset=utf-8><title>{subject}</title>{sent}{html}"


@app.post("/admin/ai")
def ai_switch(request: Request):
    """Turn the AI off/on for a client (?state=off|on). While off, chats are still saved and it keeps
    learning from the owner's replies; the owner answers everyone."""
    t = _tenant(request)
    _check_key(request, t)
    state = request.query_params.get("state")
    with store.use(t.db_path):
        if state in ("off", "on"):
            store.set_kv("ai_off", "1" if state == "off" else "0")
        return {"client": t.id, "ai": "off" if store.get_kv("ai_off") == "1" else "on"}


@app.post("/admin/import")
async def import_chats_upload(request: Request):
    """Teach the AI from an exported WhatsApp chat: the raw .txt or .zip is the request body
    (?name=file.zip, optional &owner=part of the owner's name in the export)."""
    import io, zipfile
    import import_chats
    t = _tenant(request)
    _check_key(request, t)
    body = await request.body()
    name = request.query_params.get("name", "chat.txt")
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            chats = [(n, z.read(n).decode("utf-8", "ignore")) for n in z.namelist() if n.endswith(".txt")]
    else:
        chats = [(name, body.decode("utf-8", "ignore"))]
    total, lines = import_chats.learn(chats, t.db_path, request.query_params.get("owner", ""))
    return {"client": t.id, "learned": total, "files": lines}


@app.post("/admin/forget")
def forget_chat(request: Request):
    """Reset a test chat (?phone=9715...): its history, what the AI learned from it, and its pause."""
    t = _tenant(request)
    _check_key(request, t)
    phone = "".join(ch for ch in request.query_params.get("phone", "") if ch.isdigit())
    with store.use(t.db_path):
        return {"client": t.id, "phone": phone, "learned_removed": store.forget_chat(phone) if phone else 0}


@app.post("/admin/ignore")
def ignore_number(request: Request):
    """Never let the AI answer this number (?phone=9715...&state=on|off): friends, family, staff."""
    t = _tenant(request)
    _check_key(request, t)
    phone = "".join(ch for ch in request.query_params.get("phone", "") if ch.isdigit())
    state = request.query_params.get("state", "on")
    with store.use(t.db_path):
        store.set_kv("ignore:" + phone, "1" if state == "on" else "0")
    return {"client": t.id, "phone": phone, "ignored": state == "on"}


@app.get("/admin/chat")
def show_chat(request: Request):
    """One customer's chat as the server sees it (?phone=9715...), with its pause and ignore state."""
    t = _tenant(request)
    _check_key(request, t)
    phone = "".join(ch for ch in request.query_params.get("phone", "") if ch.isdigit())
    with store.use(t.db_path):
        return {"phone": phone, "paused": store.is_paused(phone), "ignored": store.get_kv("ignore:" + phone) == "1",
                "saved_contact": store.get_kv("contact:" + phone) or "", "owner_chat": store.owner_talked(phone),
                "messages": store.history(phone)[-40:]}


@app.post("/admin/contacts")
async def upload_contacts(request: Request):
    """The owner's phone contacts as a .vcf file (request body): the AI never answers these numbers."""
    t = _tenant(request)
    _check_key(request, t)
    text = (await request.body()).decode("utf-8", "ignore")
    saved = 0
    with store.use(t.db_path):
        for card in text.split("BEGIN:VCARD")[1:]:
            name = next((l.split(":", 1)[1].strip() for l in card.splitlines() if l.startswith(("FN:", "FN;"))), "saved")
            for line in card.splitlines():
                if line.upper().startswith(("TEL", "ITEM1.TEL", "ITEM2.TEL")) and ":" in line:
                    digits = "".join(ch for ch in line.split(":", 1)[1] if ch.isdigit())
                    if digits.startswith("00"):
                        digits = digits[2:]
                    elif digits.startswith("05") and len(digits) == 10:   # UAE mobile written locally
                        digits = "971" + digits[1:]
                    if len(digits) >= 8:
                        store.set_kv("contact:" + digits, name or "saved")
                        saved += 1
    return {"client": t.id, "numbers_saved": saved}
