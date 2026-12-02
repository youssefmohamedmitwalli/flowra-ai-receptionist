"""End-of-day email to the business owner: tomorrow's visits, today's new bookings, quotes and
customers waiting for a person.

A client gets it when tenants.json has "daily_email": {"to": "owner@example.com", "at": "21:00"}.
Sent through SMTP (SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, REPORT_FROM in .env),
for example a Gmail address with an app password.
"""
import asyncio
import os
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import escape

import booking
import store
import tenants

AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
LEAD_LABELS = {"customer_name": "الاسم", "move_type": "النوع", "from_area": "من", "to_area": "إلى",
               "size": "الحجم", "floors_elevator": "الأدوار/المصعد", "move_date": "الموعد",
               "packing": "التغليف", "dismantle_install": "فك وتركيب", "notes": "ملاحظات"}


def _day(d):
    return f"{AR_DAYS[d.weekday()]} {d.day}/{d.month}"


def _who(phone):
    return f"Instagram {phone[3:]}" if phone.startswith("ig:") else f"+{phone}"


def build(tenant, now=None):
    """(subject, plain text, html) for the day that is ending, in the business's time zone."""
    biz = tenant.biz
    now = now or booking.now(biz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    tomorrow = (now + timedelta(days=1)).date()
    names = {s["id"]: s.get("name_ar") or s["name"] for s in biz["services"]}
    with store.use(tenant.db_path):
        visits = sorted(store.bookings_on(tomorrow.isoformat()), key=lambda b: b["start"])
        new_bookings = [b for b in store.since("bookings", start) if b["status"] == "confirmed"]
        leads = store.since("leads", start)
        waiting = [h for h in store.since("handoffs", start) if not h["reason"].upper().startswith("NEW ")]

    sections = []

    def section(title, lines):
        sections.append((title, lines))

    section(f"مواعيد الغد ({_day(tomorrow)}): {len(visits)}",
            [f"{b['start']} · {b['name'] or ''} · {names.get(b['service_id'], b['service_id'])} · {_who(b['phone'])}"
             + (f" · {b['address']}" if b.get("address") else "") for b in visits] or ["لا يوجد"])
    if waiting:
        section(f"⚠️ عملاء ينتظرون ردك: {len(waiting)}",
                [f"{_who(h['phone'])} · {h['reason']}" for h in waiting])
    section(f"حجوزات جديدة اليوم: {len(new_bookings)}",
            [f"{b['date']} {b['start']} · {b['name'] or ''} · {_who(b['phone'])}" for b in new_bookings] or ["لا يوجد"])
    section(f"طلبات أسعار اليوم: {len(leads)}",
            [" · ".join(f"{LEAD_LABELS.get(k, k)}: {v}" for k, v in l["data"].items()) + f" · {_who(l['phone'])}"
             for l in leads] or ["لا يوجد"])

    title = f"{biz.get('name_ar') or biz['name']}: ملخص يوم {_day(now.date())}"
    quiet = not (visits or waiting or new_bookings or leads)
    intro = "يوم هادي، ما فيه حجوزات أو طلبات جديدة." if quiet else "هذا ملخص اليوم من المساعد."
    text = title + "\n" + intro + "\n\n" + "\n\n".join(t + "\n" + "\n".join("- " + x for x in lines)
                                                     for t, lines in sections)
    html = (f'<div dir="rtl" style="font-family:Tahoma,Arial,sans-serif;font-size:15px;line-height:1.7">'
            f"<h2 style='margin:0 0 4px'>{escape(title)}</h2><p style='color:#555;margin:0 0 16px'>{escape(intro)}</p>"
            + "".join(f"<h3 style='margin:18px 0 6px'>{escape(t)}</h3><ul style='margin:0;padding-right:18px'>"
                      + "".join(f"<li>{escape(x)}</li>" for x in lines) + "</ul>" for t, lines in sections)
            + "</div>")
    return title, text, html


def send(to, subject, text, html):
    host, user = os.getenv("SMTP_HOST", ""), os.getenv("SMTP_USER", "")
    if not (host and user and to):
        print(f"[email not configured] -> {to}: {subject}")
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, os.getenv("REPORT_FROM", user), to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        s.login(user, os.getenv("SMTP_PASSWORD", ""))
        s.send_message(msg)
    return True


def due(tenant, now=None):
    """True once a day, at or after the client's chosen time, if not sent yet today."""
    cfg = tenant.daily_email
    if not cfg.get("to"):
        return False
    now = now or booking.now(tenant.biz)
    h, m = map(int, cfg.get("at", "21:00").split(":"))
    if now.hour * 60 + now.minute < h * 60 + m:
        return False
    with store.use(tenant.db_path):
        return store.get_kv("daily_email_sent") != now.date().isoformat()


def send_if_due(tenant, now=None):
    if not due(tenant, now):
        return False
    now = now or booking.now(tenant.biz)
    subject, text, html = build(tenant, now)
    ok = send(tenant.daily_email["to"], subject, text, html)
    if ok:
        with store.use(tenant.db_path):
            store.set_kv("daily_email_sent", now.date().isoformat())
    return ok


async def loop(every=300):
    """Started with the server: checks every 5 minutes whether a client's report is due."""
    while True:
        for t in tenants.all_tenants():
            try:
                await asyncio.to_thread(send_if_due, t)
            except Exception as e:  # a mail problem must never stop the server
                print("daily email failed for", t.id, type(e).__name__, e)
        await asyncio.sleep(every)
