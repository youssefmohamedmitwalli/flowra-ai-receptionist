"""The end-of-day email lists tomorrow's visits, today's bookings, quotes and waiting customers, once a day."""
import os
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import booking
import report
import store
import tenants


def make_tenant():
    d = tempfile.mkdtemp()
    return tenants.Tenant(id="movers", biz=booking.load_business("businesses/movers_demo.json"),
                          db_path=os.path.join(d, "m.db"),
                          daily_email={"to": "owner@example.com", "at": "21:00"})


def test_report_content():
    t = make_tenant()
    now = booking.now(t.biz)
    tomorrow = (now + timedelta(days=1)).date().isoformat()
    with store.use(t.db_path):
        store.add_booking("971501112222", "Ahmed", "survey", tomorrow, "10:00", "11:00", "Al Reem, Sky Tower")
        store.upsert_lead("971501112222", {"customer_name": "Ahmed", "from_area": "Al Reem", "to_area": "Khalifa City",
                                           "size": "2 bedroom", "notes": "customer sent photos/videos"})
        store.add_handoff("971503334444", "complaint: sofa arrived broken")
        store.add_handoff("971501112222", "NEW SURVEY VISIT - tomorrow 10:00")
    subject, text, html = report.build(t, now)
    assert "ملخص يوم" in subject
    assert "10:00 · Ahmed" in text and "Al Reem, Sky Tower" in text
    assert "عملاء ينتظرون ردك: 1" in text and "sofa arrived broken" in text and "NEW SURVEY" not in text
    assert "طلبات أسعار اليوم: 1" in text and "customer sent photos/videos" in text
    assert 'dir="rtl"' in html and "&lt;" not in subject


def test_quiet_day():
    t = make_tenant()
    _, text, _ = report.build(t)
    assert "يوم هادي" in text


def test_sent_once_a_day_after_the_hour(monkeypatch):
    t = make_tenant()
    sent = []
    monkeypatch.setattr(report, "send", lambda to, s, txt, h: sent.append(to) or True)
    tz = ZoneInfo(t.biz["timezone"])
    assert not report.send_if_due(t, datetime(2026, 10, 22, 20, 59, tzinfo=tz))
    assert report.send_if_due(t, datetime(2026, 10, 22, 21, 0, tzinfo=tz))
    assert not report.send_if_due(t, datetime(2026, 10, 22, 23, 0, tzinfo=tz))
    assert report.send_if_due(t, datetime(2026, 10, 23, 21, 5, tzinfo=tz))
    assert sent == ["owner@example.com", "owner@example.com"]


def test_no_email_without_address():
    t = make_tenant()
    t.daily_email = {}
    assert not report.due(t)
