import os
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")

import booking  # noqa: E402
import store  # noqa: E402

store.init()
BIZ = booking.load_business("businesses/salon_demo.json")
TZ = ZoneInfo(BIZ["timezone"])


def next_weekday(name):
    d = datetime.now(TZ).date() + timedelta(days=1)
    while booking.WEEKDAYS[d.weekday()] != name:
        d += timedelta(days=1)
    return d.isoformat()


def test_slots_respect_hours():
    day = next_weekday("fri")  # Friday opens 14:00
    slots, status = booking.open_slots(BIZ, day, "pedicure")
    assert status == "ok"
    assert slots[0] == "14:00" and slots[-1] == "21:00"  # 60-min service must end by 22:00


def test_capacity_and_overlap():
    day = next_weekday("mon")
    for i in range(3):  # capacity is 3
        r = booking.book(BIZ, f"97150000000{i}", f"C{i}", day, "16:00", "mani_pedi")
        assert r["ok"], r
    r = booking.book(BIZ, "971500000009", "X", day, "16:00", "manicure")
    assert not r["ok"] and r["error"] == "time_not_available"
    slots, _ = booking.open_slots(BIZ, day, "manicure")
    assert "16:00" not in slots and "15:00" in slots and "17:30" in slots
    assert "15:30" not in slots  # 15:30-16:15 overlaps the full 16:00 block


def test_past_and_far_dates():
    past = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
    assert booking.check_availability(BIZ, past, "facial")["error"] == "date_in_past"
    far = (datetime.now(TZ).date() + timedelta(days=60)).isoformat()
    assert booking.check_availability(BIZ, far, "facial")["error"] == "too_far_ahead"


def test_service_lookup_ar_en():
    assert booking.find_service(BIZ, "بديكير")["id"] == "pedicure"
    assert booking.find_service(BIZ, "Gel Polish")["id"] == "gel_nails"
    assert booking.check_availability(BIZ, next_weekday("tue"), "massage")["ok"] is False


def test_cancel_only_own_booking():
    day = next_weekday("wed")
    r = booking.book(BIZ, "971511111111", "Sara", day, "11:00", "threading")
    assert not booking.cancel(BIZ, "971522222222", r["booking_id"])["ok"]
    assert booking.cancel(BIZ, "971511111111", r["booking_id"])["ok"]
    assert booking.my_bookings(BIZ, "971511111111")["bookings"] == []


def test_movers_survey_and_quote_tool():
    import llm
    movers = booking.load_business("businesses/movers_demo.json")
    names = [d["name"] for d in llm.tools_for(movers)[0]["functionDeclarations"]]
    assert "create_quote_request" in names
    assert "create_quote_request" not in [d["name"] for d in llm.tools_for(BIZ)[0]["functionDeclarations"]]
    alerts = []
    r = llm.run_tool(movers, "971500000077", "create_quote_request",
                     {"customer_name": "Ahmed", "move_type": "home", "from_area": "Musaffah",
                      "to_area": "Al Reem", "size": "2 bedroom"}, lambda p, m: alerts.append(m))
    assert r["ok"] and alerts and alerts[0].startswith("NEW QUOTE")
    r2 = llm.run_tool(movers, "971500000077", "create_quote_request", {"move_date": "next week"},
                      lambda p, m: alerts.append(m))
    assert r2["updated"] and len(alerts) == 1 and len(store.all_leads()) == 1
    assert store.all_leads()[0]["data"]["from_area"] == "Musaffah"
    day = next_weekday("sun")
    slots, status = booking.open_slots(movers, day, "survey")
    assert status == "ok" and slots[0] == "08:00"


def test_prompt_is_human_and_has_rules():
    from prompt import build_system_prompt
    p = build_system_prompt(booking.load_business("businesses/movers_demo.json"))
    assert "MIRROR the customer" in p and "NEVER give a price" in p and "MASCULINE" in p


def test_split_human():
    import whatsapp
    assert whatsapp.split_human("هلا والله\n\nالشقة كم غرفة؟") == ["هلا والله", "الشقة كم غرفة؟"]
    assert whatsapp.split_human("one line") == ["one line"]


def test_survey_needs_location():
    import llm, whatsapp
    movers = booking.load_business("businesses/movers_demo.json")
    day = next_weekday("mon")
    r = llm.run_tool(movers, "971500000088", "book_appointment",
                     {"customer_name": "Mohamed", "date": day, "time": "10:00", "service": "survey"})
    assert r["error"] == "address_missing"
    alerts = []
    r = llm.run_tool(movers, "971500000088", "book_appointment",
                     {"customer_name": "Mohamed", "date": day, "time": "10:00", "service": "survey",
                      "address": "https://maps.google.com/?q=24.33,54.62"}, lambda p, m: alerts.append(m))
    assert r["ok"] and r["address"] and alerts[0].startswith("NEW SURVEY")
    wh = {"entry": [{"changes": [{"value": {"messages": [{"id": "x", "from": "9715", "type": "location",
          "location": {"latitude": 24.33, "longitude": 54.62, "name": "Bani Yas"}}]}}]}]}
    (_, _, _, text, _), = list(whatsapp.parse_incoming(wh))
    assert "maps.google.com/?q=24.33,54.62" in text and "Bani Yas" in text


def test_human_reply_pauses_ai_and_after_hours():
    import importlib, os
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import whatsapp
    echo = {"entry": [{"changes": [{"field": "smb_message_echoes", "value": {"message_echoes": [
        {"from": "971508199942", "to": "971500000123", "id": "e1", "type": "text", "text": {"body": "hi"}}]}}]}]}
    assert whatsapp.parse_owner_replies(echo) == [("", "971500000123", "hi")]
    store.pause("971500000123", 12)
    assert store.is_paused("971500000123") and not store.is_paused("971500000999")
    import app
    t = app.tenants.default()
    assert app.ai_should_answer(t, "971500000123") is False
    t.ai_mode = "after_hours"
    tz = ZoneInfo(t.biz["timezone"])
    open_t = datetime(2026, 10, 19, 11, 0, tzinfo=tz)   # Monday 11:00
    late_t = datetime(2026, 10, 19, 23, 0, tzinfo=tz)   # Monday 23:00
    assert app.ai_should_answer(t, "971500000777", open_t) is False
    assert app.ai_should_answer(t, "971500000777", late_t) is True
    t.ai_mode = "always"


def test_handover_pauses_ai_but_new_lead_does_not():
    import llm
    movers = booking.load_business("businesses/movers_demo.json")
    llm.run_tool(movers, "971500004444", "notify_owner", {"reason": "complaint: sofa arrived broken"})
    assert store.is_paused("971500004444")
    llm.run_tool(movers, "971500005555", "notify_owner", {"reason": "NEW LEAD: salon in Dubai wants a demo"})
    assert not store.is_paused("971500005555")


def test_reply_stops_at_first_question():
    import whatsapp
    assert whatsapp.split_human("ماشي، تمام 👍\n\nالمكتب في دور أرضي ولا دور تاني؟ وفي مصعد ولا لأ؟") == \
        ["ماشي، تمام 👍", "المكتب في دور أرضي ولا دور تاني؟"]
    assert whatsapp.split_human("تمام\n\nالاسم الكريم؟\n\nواللوكيشن؟") == ["تمام", "الاسم الكريم؟"]
    assert whatsapp.split_human("حجزت لك.") == ["حجزت لك."]
