"""Two clients on one server: messages reach the right client and data never leaks between them."""
import hashlib
import hmac
import json
import os
import tempfile

import pytest

TMP = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(TMP, "default.db"))

from fastapi.testclient import TestClient  # noqa: E402

import app  # noqa: E402
import booking  # noqa: E402
import instagram  # noqa: E402
import llm  # noqa: E402
import store  # noqa: E402
import tenants  # noqa: E402
import whatsapp  # noqa: E402


@pytest.fixture()
def world(monkeypatch):
    d = tempfile.mkdtemp()
    monkeypatch.setenv("SALON_WA_TOKEN", "tok-salon")
    cfg = {"tenants": [
        {"id": "salon", "business_file": "businesses/salon_demo.json", "db_path": f"{d}/salon.db",
         "owner_whatsapp": "971500000001", "admin_key": "salon-key",
         "whatsapp": {"phone_number_id": "111", "token": "$SALON_WA_TOKEN"},
         "instagram": {"account_id": "ig-salon", "token": "ig-tok-salon"}},
        {"id": "egy", "business_file": "businesses/flowra.json", "db_path": f"{d}/egy.db",
         "owner_whatsapp": "201000000003",
         "whatsapp": {"provider": "360dialog", "api_key": "d360-key", "webhook_secret": "s3cret"}},
        {"id": "movers", "business_file": "businesses/movers_demo.json", "db_path": f"{d}/movers.db",
         "owner_whatsapp": "971500000002", "admin_key": "movers-key",
         "whatsapp": {"phone_number_id": "222", "token": "tok-movers"}},
    ]}
    path = os.path.join(d, "tenants.json")
    with open(path, "w") as f:
        json.dump(cfg, f)
    tenants.load(path)

    sent = []

    async def wa_send(to, body, creds=None):
        c = creds or {}
        sent.append(("wa", c.get("phone_number_id") or c.get("api_key"), to, body))

    async def ig_send(to, body, creds):
        sent.append(("ig", creds.get("account_id"), to, body))

    async def nothing(*a, **k):
        return ""

    calls = []

    async def fake_reply(biz, user, text, on_handoff=None, channel="whatsapp"):
        calls.append((biz["name"], user, channel, store.path()))
        if text is None:   # already stored by the handler
            text = [t for r, t in store.history(user) if r == "user"][-1]
        else:
            store.add_message(user, "user", text)
        if "human" in text and on_handoff:
            on_handoff(user, "asked for a person")
        return f"hello from {biz['name']}\n\nsecond bubble"

    monkeypatch.setattr(whatsapp, "send_text", wa_send)
    monkeypatch.setattr(whatsapp, "mark_read_typing", nothing)
    monkeypatch.setattr(whatsapp, "typing_delay", lambda _t: 0)
    monkeypatch.setattr(instagram, "send_text", ig_send)
    monkeypatch.setattr(instagram, "typing", nothing)
    monkeypatch.setattr(instagram, "username", nothing)
    monkeypatch.setattr(llm, "reply", fake_reply)
    monkeypatch.setattr(app, "REPLY_WAIT", 0.05)
    monkeypatch.setattr(whatsapp, "APP_SECRET", "")
    monkeypatch.setattr(instagram, "APP_SECRET", "")
    yield {"client": TestClient(app.app), "sent": sent, "calls": calls, "dir": d}
    tenants.load(os.path.join(d, "missing.json"))   # back to the single .env client


def wa_msg(number_id, msg_id, frm, text):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": number_id},
        "messages": [{"id": msg_id, "from": frm, "type": "text", "text": {"body": text}}]}}]}]}


def ig_msg(account, mid, sender, text, echo=False):
    ev = {"sender": {"id": account if echo else sender}, "recipient": {"id": sender if echo else account},
          "message": {"mid": mid, "text": text, **({"is_echo": True} if echo else {})}}
    return {"object": "instagram", "entry": [{"id": account, "messaging": [ev]}]}


def test_env_values_and_lookup(world):
    assert tenants.get("salon").whatsapp["token"] == "tok-salon"
    assert tenants.by_whatsapp("222").id == "movers"
    assert tenants.by_instagram("ig-salon").id == "salon"
    assert tenants.by_instagram("nope") is None


def test_whatsapp_routes_to_right_client(world):
    c, sent, calls = world["client"], world["sent"], world["calls"]
    c.post("/webhook", json=wa_msg("222", "m1", "971555000111", "hi"))
    assert calls == [(tenants.get("movers").biz["name"], "971555000111", "whatsapp", tenants.get("movers").db_path)]
    assert [s[:3] for s in sent] == [("wa", "222", "971555000111")] * 2
    with store.use(tenants.get("movers").db_path):
        assert store.history("971555000111")
    with store.use(tenants.get("salon").db_path):
        assert store.history("971555000111") == []


def test_unknown_number_and_duplicates_ignored(world):
    c, calls = world["client"], world["calls"]
    c.post("/webhook", json=wa_msg("999", "m2", "971555000111", "hi"))
    assert calls == []
    c.post("/webhook", json=wa_msg("111", "m3", "971555000111", "hi"))
    c.post("/webhook", json=wa_msg("111", "m3", "971555000111", "hi"))   # Meta retry
    assert len(calls) == 1


def test_instagram_routes_and_replies_in_dm(world):
    c, sent, calls = world["client"], world["sent"], world["calls"]
    c.post("/webhook", json=ig_msg("ig-salon", "mid1", "igsid-42", "do you have gel nails?"))
    assert calls[0][1:3] == ("ig:igsid-42", "instagram")
    assert sent[0] == ("ig", "ig-salon", "igsid-42", f"hello from {tenants.get('salon').biz['name']}")


def test_instagram_handoff_alerts_owner_from_client_number(world):
    c, sent = world["client"], world["sent"]
    c.post("/webhook", json=ig_msg("ig-salon", "mid2", "igsid-7", "I want a human"))
    alerts = [s for s in sent if s[0] == "wa"]
    assert alerts and alerts[0][1] == "111" and alerts[0][2] == "971500000001"
    assert "Instagram" in alerts[0][3]


def test_instagram_echo_pauses_only_for_human_replies(world):
    c, calls = world["client"], world["calls"]
    salon = tenants.get("salon")
    instagram._remember("our-mid", "igsid-1", "sent by the AI")
    c.post("/webhook", json=ig_msg("ig-salon", "our-mid", "igsid-1", "sent by the AI", echo=True))
    with store.use(salon.db_path):
        assert not store.is_paused("ig:igsid-1")
    c.post("/webhook", json=ig_msg("ig-salon", "staff-mid", "igsid-1", "hi it's Mona", echo=True))
    with store.use(salon.db_path):
        assert store.is_paused("ig:igsid-1")
    c.post("/webhook", json=ig_msg("ig-salon", "mid3", "igsid-1", "thanks Mona"))
    assert calls == []   # a person took over this chat


def test_bookings_are_separate_per_client(world):
    from datetime import timedelta
    d = world["dir"]
    biz = dict(tenants.get("salon").biz, capacity=1)
    day = booking.now(biz).date() + timedelta(days=1)
    while booking.WEEKDAYS[day.weekday()] != "mon":
        day += timedelta(days=1)
    day = day.isoformat()
    with store.use(os.path.join(d, "a.db")):
        assert booking.book(biz, "1", "A", day, "16:00", "manicure")["ok"]
        assert not booking.book(biz, "2", "B", day, "16:00", "manicure")["ok"]
    with store.use(os.path.join(d, "b.db")):   # another client's calendar is still free
        assert booking.book(biz, "3", "C", day, "16:00", "manicure")["ok"]


def test_admin_keys_are_per_client(world):
    c = world["client"]
    assert c.get("/admin?tenant=salon&key=salon-key").status_code == 200
    assert c.get("/admin?tenant=movers&key=salon-key").status_code == 403
    assert c.get("/admin?tenant=ghost&key=salon-key").status_code == 404


def test_signature_accepts_either_app_secret(world, monkeypatch):
    monkeypatch.setattr(whatsapp, "APP_SECRET", "wa-secret")
    monkeypatch.setattr(instagram, "APP_SECRET", "ig-secret")
    body = json.dumps(ig_msg("ig-salon", "mid9", "igsid-9", "hi")).encode()
    sig = "sha256=" + hmac.new(b"ig-secret", body, hashlib.sha256).hexdigest()
    c = world["client"]
    h = {"content-type": "application/json"}
    assert c.post("/webhook", content=body, headers={**h, "x-hub-signature-256": sig}).status_code == 200
    assert c.post("/webhook", content=body, headers={**h, "x-hub-signature-256": "sha256=bad"}).status_code == 401


def test_instagram_message_kinds():
    p = {"object": "instagram", "entry": [{"id": "A", "messaging": [
        {"sender": {"id": "u"}, "recipient": {"id": "A"},
         "message": {"mid": "1", "text": "price?", "reply_to": {"story": {"id": "s", "url": "x"}}}},
        {"sender": {"id": "u"}, "recipient": {"id": "A"},
         "message": {"mid": "2", "attachments": [{"type": "image", "payload": {"url": "x"}}]}},
        {"sender": {"id": "u"}, "recipient": {"id": "A"}, "postback": {"mid": "3", "title": "Book now"}},
        {"sender": {"id": "u"}, "recipient": {"id": "A"}, "message": {"mid": "4", "is_deleted": True}},
        {"sender": {"id": "u"}, "recipient": {"id": "A"}, "read": {"mid": "1"}},
    ]}]}
    got = [t for *_, t in instagram.parse_incoming(p)]
    assert got == ["[replying to the business's Instagram story] price?", "[customer sent a photo]", "Book now"]
    assert instagram.split_for_instagram(["a " * 700]) and all(
        len(x) <= instagram.MAX_LEN for x in instagram.split_for_instagram(["a " * 700]))


def test_instagram_prompt():
    from prompt import build_system_prompt
    biz = booking.load_business("businesses/salon_demo.json")
    p = build_system_prompt(biz, "instagram")
    assert "Instagram assistant" in p and "INSTAGRAM DMs" in p and "location pin here" in p
    assert "INSTAGRAM DMs" not in build_system_prompt(biz)


def test_360dialog_route_needs_the_secret(world):
    c, calls = world["client"], world["calls"]
    body = wa_msg("whatever-360-sends", "d1", "201011112222", "ازيك، عايز اعرف بتعملوا ايه")
    assert c.post("/webhook/360/egy", json=body).status_code == 401
    assert c.post("/webhook/360/egy", json=body, headers={"x-flowra-key": "nope"}).status_code == 401
    assert c.post("/webhook/360/salon", json=body, headers={"x-flowra-key": "s3cret"}).status_code == 401
    assert calls == []
    assert c.post("/webhook/360/egy", json=body, headers={"x-flowra-key": "s3cret"}).status_code == 200
    assert calls[0][1:3] == ("201011112222", "whatsapp") and calls[0][3] == tenants.get("egy").db_path
    assert {s[1] for s in world["sent"]} == {"d360-key"}


def test_360dialog_owner_reply_from_the_app_pauses_ai(world):
    c, calls = world["client"], world["calls"]
    echo = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "smb_message_echoes",
            "value": {"message_echoes": [{"from": "201000000000", "to": "201033334444", "id": "e9",
                                          "type": "text", "text": {"body": "أهلا، معاك يوسف"}}]}}]}]}
    h = {"x-flowra-key": "s3cret"}
    c.post("/webhook/360/egy", json=echo, headers=h)
    c.post("/webhook/360/egy", json=wa_msg("x", "d2", "201033334444", "تمام شكرا"), headers=h)
    assert calls == []


def test_360dialog_endpoint():
    url, headers = whatsapp._endpoint({"provider": "360dialog", "api_key": "k"})
    assert url == "https://waba-v2.360dialog.io/messages" and headers == {"D360-API-KEY": "k"}
    assert whatsapp._endpoint({"provider": "360dialog"}) is None
    url, headers = whatsapp._endpoint({"phone_number_id": "123", "token": "t"})
    assert url.endswith("/123/messages") and headers["Authorization"] == "Bearer t"


def test_ai_learns_from_owner_replies(world):
    c = world["client"]
    h = {"x-flowra-key": "s3cret"}
    c.post("/webhook/360/egy", json=wa_msg("x", "L1", "201055556666", "بكام نقل شقة تلات أوض؟"), headers=h)
    echo = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "smb_message_echoes",
            "value": {"message_echoes": [{"from": "201000000000", "to": "201055556666", "id": "e10", "type": "text",
                                          "text": {"body": "يا هلا بيك يا باشا، ابعتلي صور العفش وأنا أظبطلك"}}]}}]}]}
    c.post("/webhook/360/egy", json=echo, headers=h)
    egy = tenants.get("egy")
    with store.use(egy.db_path):
        ex = store.owner_examples()
        assert ex == [("بكام نقل شقة تلات أوض؟", "يا هلا بيك يا باشا، ابعتلي صور العفش وأنا أظبطلك")]
        assert store.history("201055556666")[-1] == ("model", "يا هلا بيك يا باشا، ابعتلي صور العفش وأنا أظبطلك")
    from prompt import build_system_prompt
    p = build_system_prompt(egy.biz, "whatsapp", ex)
    assert "HOW THE OWNER REALLY REPLIES" in p and "ابعتلي صور العفش" in p and "never copy prices" in p
    assert "HOW THE OWNER REALLY REPLIES" not in build_system_prompt(egy.biz)
    page = c.get("/admin?tenant=egy").text
    assert "What the AI learned from the owner" in page and "ابعتلي صور العفش" in page


def test_messages_in_a_row_get_one_reply(world):
    import asyncio
    t, calls, sent = tenants.get("egy"), world["calls"], world["sent"]

    async def burst():
        await asyncio.gather(app._handle_whatsapp(t, "201077778888", "٣ غرف وصالة", "b1"),
                             app._handle_whatsapp(t, "201077778888", "سلام عليكم", "b2"))
    asyncio.run(burst())
    assert len(calls) == 1
    with store.use(t.db_path):
        users = [x for r, x in store.history("201077778888") if r == "user"]
    assert users == ["٣ غرف وصالة", "سلام عليكم"]
    assert {s[2] for s in sent} == {"201077778888"}


def test_customer_file_reaches_the_prompt():
    import llm
    from datetime import timedelta
    from prompt import build_system_prompt
    movers = booking.load_business("businesses/movers_demo.json")
    with store.use(os.path.join(tempfile.mkdtemp(), "cf.db")):
        assert llm.customer_file(movers, "971509990000") == ""
        store.upsert_lead("971509990000", {"from_area": "Khalifa City", "to_area": "Al Reem", "size": "3 bedroom"})
        day = (booking.now(movers).date() + timedelta(days=1)).isoformat()
        store.add_booking("971509990000", "Ahmed", "survey", day, "17:00", "18:00", "Al Reem, Sky Tower")
        cf = llm.customer_file(movers, "971509990000")
    assert "from_area: Khalifa City" in cf and "Already booked" in cf and "17:00" in cf and "Ahmed" in cf
    p = build_system_prompt(movers, "whatsapp", None, cf)
    assert "THIS CUSTOMER" in p and "Already booked" in p and "ONE thing per message" in p


def test_ai_switch_off_and_on(world):
    c, calls = world["client"], world["calls"]
    h = {"x-flowra-key": "s3cret"}
    assert c.post("/admin/ai?tenant=egy&state=off").json() == {"client": "egy", "ai": "off"}
    c.post("/webhook/360/egy", json=wa_msg("x", "off1", "201099990000", "السلام عليكم"), headers=h)
    assert calls == []
    with store.use(tenants.get("egy").db_path):
        assert store.history("201099990000")[-1] == ("user", "السلام عليكم")
    assert c.post("/admin/ai?tenant=egy&state=on").json()["ai"] == "on"
    c.post("/webhook/360/egy", json=wa_msg("x", "on1", "201099990000", "هلا"), headers=h)
    assert len(calls) == 1


def test_upload_exported_chat_teaches_the_owner_style(world):
    c = world["client"]
    export = ("23/10/2026, 10:00 - Ahmed: السلام عليكم ابي انقل فيلا\n"
              "23/10/2026, 10:01 - Sahra Movers: وعليكم السلام هلا والله، من وين لوين؟\n").encode()
    assert c.post("/admin/import?tenant=movers&name=a.txt", content=export).status_code in (401, 403)
    r = c.post("/admin/import?tenant=movers&key=movers-key&name=a.txt&owner=Sahra", content=export).json()
    assert r["learned"] == 1
    with store.use(tenants.get("movers").db_path):
        assert "هلا والله" in store.owner_examples()[0][1]


def test_forget_a_test_chat(world):
    c = world["client"]
    with store.use(tenants.get("movers").db_path):
        store.add_message("201000000009", "user", "يوم الخميس ده")
        store.learn_owner_reply("201000000009", "مفيش حاجة اسمها ده")
        store.pause("201000000009")
    r = c.post("/admin/forget?tenant=movers&key=movers-key&phone=+20 100 000 0009").json()
    assert r["learned_removed"] == 1
    with store.use(tenants.get("movers").db_path):
        assert store.history("201000000009") == [] and not store.is_paused("201000000009")
        assert store.owner_examples() == []


def echo(text, to="971505307544"):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "x"}, "message_echoes": [{"to": to, "type": "text", "text": {"body": text}}]}}]}]}


def test_business_app_auto_greeting_never_pauses_the_ai(world):
    c, calls = world["client"], world["calls"]
    h = {"X-Flowra-Key": "s3cret"}
    c.post("/webhook/360/egy", json=echo("Thank you for contacting على كيفك لنقل الاثاث! Please let us know how we can help you."), headers=h)
    with store.use(tenants.get("egy").db_path):
        assert not store.is_paused("971505307544") and store.owner_examples() == []
    c.post("/webhook/360/egy", json=wa_msg("x", "cust1", "971505307544", "بدي استفسر على نقل بيتي"), headers=h)
    assert len(calls) == 1
    c.post("/webhook/360/egy", json=echo("مرحبا استاذ وسيم"), headers=h)   # the owner typing still pauses
    with store.use(tenants.get("egy").db_path):
        assert store.is_paused("971505307544")


def test_ignored_numbers_never_get_the_ai(world):
    c, calls = world["client"], world["calls"]
    h = {"X-Flowra-Key": "s3cret"}
    with store.use(tenants.get("egy").db_path):
        store.set_kv("ignore:971500000077", "1")
    c.post("/webhook/360/egy", json=wa_msg("x", "fr1", "971500000077", "شو أخبارك يا رجال"), headers=h)
    assert calls == []


def test_owner_saved_contacts_are_answered_by_him(world):
    c, calls = world["client"], world["calls"]
    h = {"X-Flowra-Key": "s3cret"}
    sync = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "smb_app_state_sync", "value": {
        "state_sync": [{"type": "contact", "action": "add", "contact": {"full_name": "Wasim", "phone_number": "+971 50 111 2222"}}]}}]}]}
    c.post("/webhook/360/egy", json=sync, headers=h)
    c.post("/webhook/360/egy", json=wa_msg("x", "f1", "971501112222", "هلا ابو يوسف"), headers=h)
    assert calls == []   # a saved contact: the owner answers
    c.post("/webhook/360/egy", json=wa_msg("x", "n1", "971509998888", "مرحبا بدي انقل"), headers=h)
    assert len(calls) == 1   # an unknown number: the AI answers
    rev = wa_msg("x", "r1", "971509997777", "")
    rev["entry"][0]["changes"][0]["value"]["messages"][0]["type"] = "revoke"
    c.post("/webhook/360/egy", json=rev, headers=h)
    assert len(calls) == 1   # a deleted message is not a question


def test_upload_owner_contacts_vcf(world):
    c, calls = world["client"], world["calls"]
    vcf = "BEGIN:VCARD\nVERSION:3.0\nFN:Wasim\nTEL;type=CELL:050 530 7544\nEND:VCARD\nBEGIN:VCARD\nFN:Ali\nTEL:+20 112 434 0226\nEND:VCARD\n"
    assert c.post("/admin/contacts?tenant=movers&key=movers-key", content=vcf.encode()).json()["numbers_saved"] == 2
    with store.use(tenants.get("movers").db_path):
        assert store.get_kv("contact:971505307544") == "Wasim" and store.get_kv("contact:201124340226") == "Ali"


def test_chat_the_owner_typed_in_stays_his_for_good(world):
    c, calls = world["client"], world["calls"]
    h = {"X-Flowra-Key": "s3cret"}
    c.post("/webhook/360/egy", json=echo("هلا حبيبي، شو أخبارك؟", to="971502223333"), headers=h)
    with store.use(tenants.get("egy").db_path):
        with store._lock, store._conn() as con:
            con.execute("DELETE FROM paused")
    c.post("/webhook/360/egy", json=wa_msg("x", "fr9", "971502223333", "تمام الحمدلله، وانت؟"), headers=h)
    assert calls == []
    c.post("/webhook/360/egy", json=wa_msg("x", "nw9", "971504445555", "مرحبا بدي انقل"), headers=h)
    assert len(calls) == 1   # a new number still gets the AI
