"""Business config + availability / booking logic (no AI here, pure rules)."""
import json
import os
from datetime import date as Date, datetime, timedelta
from zoneinfo import ZoneInfo

import store

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
BUSINESS_FILE = os.getenv("BUSINESS_FILE", "businesses/movers_demo.json")


def load_business(path=None):
    with open(path or BUSINESS_FILE, encoding="utf-8") as f:
        return json.load(f)


def now(biz):
    return datetime.now(ZoneInfo(biz["timezone"]))


def _t(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _s(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def find_service(biz, query):
    q = (query or "").strip().lower()
    for s in biz["services"]:
        if q in (s["id"].lower(), s["name"].lower(), s["name_ar"]):
            return s
    for s in biz["services"]:
        if q and (q in s["name"].lower() or q in s["name_ar"] or q in s["id"]):
            return s
    return None


def open_slots(biz, day: str, service_id: str, current=None):
    """Return list of 'HH:MM' start times free for this service on day (YYYY-MM-DD)."""
    svc = find_service(biz, service_id)
    if not svc:
        return None, "unknown_service"
    d = Date.fromisoformat(day)
    current = current or now(biz)
    today = current.date()
    if d < today:
        return [], "date_in_past"
    if d > today + timedelta(days=biz.get("booking_days_ahead", 14)):
        return [], "too_far_ahead"
    hours = biz["hours"].get(WEEKDAYS[d.weekday()])
    if not hours:
        return [], "closed"
    open_m, close_m = _t(hours[0]), _t(hours[1])
    step = biz.get("slot_minutes", 30)
    dur = svc["minutes"]
    cap = biz.get("capacity", 1)
    earliest = open_m
    if d == today:
        earliest = max(open_m, current.hour * 60 + current.minute + biz.get("min_notice_minutes", 30))
    taken = [(_t(b["start"]), _t(b["end"])) for b in store.bookings_on(day)]
    slots = []
    t = open_m
    while t + dur <= close_m:
        if t >= earliest:
            overlap = sum(1 for (a, b) in taken if a < t + dur and t < b)
            if overlap < cap:
                slots.append(_s(t))
        t += step
    return slots, "ok"


def check_availability(biz, date: str, service: str):
    svc = find_service(biz, service)
    if not svc:
        return {"ok": False, "error": "Service not found. Valid services: "
                + ", ".join(s["id"] for s in biz["services"])}
    try:
        slots, status = open_slots(biz, date, svc["id"])
    except ValueError:
        return {"ok": False, "error": "Date must be YYYY-MM-DD"}
    d = Date.fromisoformat(date)
    out = {"ok": status == "ok", "date": date, "weekday": WEEKDAYS[d.weekday()],
           "service": svc["name"], "service_ar": svc["name_ar"],
           "minutes": svc["minutes"], "price": f'{svc["price"]} {biz["currency"]}'}
    if status != "ok":
        out["error"] = status
    elif not slots:
        out["error"] = "fully_booked"
    else:
        out["free_times"] = slots
    return out


def book(biz, phone, customer_name, date, time, service, address=None):
    svc = find_service(biz, service)
    if not svc:
        return {"ok": False, "error": "Service not found"}
    slots, status = open_slots(biz, date, svc["id"])
    if status != "ok":
        return {"ok": False, "error": status}
    if time not in slots:
        return {"ok": False, "error": "time_not_available", "free_times": slots[:8]}
    end = _s(_t(time) + svc["minutes"])
    bid = store.add_booking(phone, customer_name, svc["id"], date, time, end, address)
    return {"ok": True, "booking_id": bid, "name": customer_name, "service": svc["name"],
            "service_ar": svc["name_ar"], "date": date, "time": time, "ends": end,
            "price": f'{svc["price"]} {biz["currency"]}', "address": address}


def my_bookings(biz, phone):
    rows = store.bookings_for(phone, now(biz).date().isoformat())
    names = {s["id"]: s["name"] for s in biz["services"]}
    return {"ok": True, "bookings": [
        {"booking_id": r["id"], "service": names.get(r["service_id"], r["service_id"]),
         "date": r["date"], "time": r["start"]} for r in rows]}


def cancel(biz, phone, booking_id):
    ok = store.cancel_booking(int(booking_id), phone)
    return {"ok": ok} if ok else {"ok": False, "error": "booking_not_found_for_this_number"}
