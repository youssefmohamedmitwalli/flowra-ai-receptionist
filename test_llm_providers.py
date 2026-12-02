"""The AI answers through Gemini or an OpenAI-compatible endpoint (OmniRoute), and one backs up the other."""
import asyncio
import functools
import json
import os
import tempfile
from datetime import timedelta

import httpx
import pytest

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

import booking  # noqa: E402
import llm  # noqa: E402
import store  # noqa: E402

SALON = booking.load_business("businesses/salon_demo.json")


def next_monday():
    d = booking.now(SALON).date() + timedelta(days=1)
    while booking.WEEKDAYS[d.weekday()] != "mon":
        d += timedelta(days=1)
    return d.isoformat()


@pytest.fixture()
def net(monkeypatch):
    """Fake Gemini and OmniRoute. `routes` maps a host to a list of responses (dicts or status codes)."""
    routes, seen = {}, []

    def handler(request):
        host = request.url.host
        seen.append((host, json.loads(request.content or b"{}")))
        out = routes[host].pop(0)
        return httpx.Response(out) if isinstance(out, int) else httpx.Response(200, json=out)

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient",
                        functools.partial(real, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(llm, "OPENAI_BASE", "http://omniroute.test/v1")
    monkeypatch.setattr(llm, "OPENAI_KEY", "omni-key")
    monkeypatch.setattr(llm, "OPENAI_MODEL", "auto")
    monkeypatch.setattr(llm, "_model_cache", {"name": "gemini-test"})
    monkeypatch.setattr(llm, "GEMINI_BACKUPS", ["gemini-backup"])
    monkeypatch.setattr(llm, "ANTHROPIC_KEY", "")   # never call the real Claude from tests
    real_sleep = asyncio.sleep
    monkeypatch.setattr(llm.asyncio, "sleep", lambda *_: real_sleep(0))
    with store.use(os.path.join(tempfile.mkdtemp(), "p.db")):
        yield routes, seen


def openai_text(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def test_omniroute_as_primary_books_with_tools(net, monkeypatch):
    routes, seen = net
    monkeypatch.setattr(llm, "GEMINI_KEY", "")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "openai")
    day = next_monday()
    routes["omniroute.test"] = [
        {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {
                "name": "book_appointment",
                "arguments": json.dumps({"customer_name": "Mona", "date": day, "time": "16:00", "service": "pedicure"})}}]}}]},
        openai_text("تم، حجزتلج باديكير الاثنين ٤ العصر"),
    ]
    out = asyncio.run(llm.reply(SALON, "97150001", "ابي باديكير الاثنين ٤ العصر، اسمي منى"))
    assert out.startswith("تم")
    first, second = seen[0][1], seen[1][1]
    assert first["model"] == "auto" and first["messages"][0]["role"] == "system"
    assert {t["function"]["name"] for t in first["tools"]} >= {"book_appointment", "check_availability"}
    assert first["tools"][0]["function"]["parameters"]["type"] == "object"
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "c1" and json.loads(tool_msg["content"])["ok"]
    assert [b["start"] for b in store.bookings_on(day)] == ["16:00"]


def test_gemini_failure_falls_back_to_omniroute(net, monkeypatch):
    routes, seen = net
    monkeypatch.setattr(llm, "GEMINI_KEY", "g-key")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "gemini")
    routes["generativelanguage.googleapis.com"] = [429, 503]   # main model, then the backup
    routes["omniroute.test"] = [openai_text("Hi! What can I book for you?")]
    out = asyncio.run(llm.reply(SALON, "97150002", "hi"))
    assert out == "Hi! What can I book for you?"
    assert seen[-1][0] == "omniroute.test"


def test_both_down_gives_the_polite_fallback(net, monkeypatch):
    routes, _ = net
    monkeypatch.setattr(llm, "GEMINI_KEY", "g-key")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "gemini")
    routes["generativelanguage.googleapis.com"] = [500, 500]
    routes["omniroute.test"] = [503]
    assert asyncio.run(llm.reply(SALON, "97150003", "مرحبا")) == llm._fallback("مرحبا")


def test_gemini_answers_first_when_it_works(net, monkeypatch):
    routes, seen = net
    monkeypatch.setattr(llm, "GEMINI_KEY", "g-key")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "gemini")
    routes["generativelanguage.googleapis.com"] = [
        {"candidates": [{"content": {"parts": [{"text": "هلا والله"}]}}]}]
    assert asyncio.run(llm.reply(SALON, "97150004", "السلام عليكم")) == "هلا والله"
    assert {h for h, _ in seen} == {"generativelanguage.googleapis.com"}


def test_busy_gemini_model_switches_to_backup_model(net, monkeypatch):
    routes, seen = net
    monkeypatch.setattr(llm, "GEMINI_KEY", "g-key")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "gemini")
    routes["generativelanguage.googleapis.com"] = [
        503, {"candidates": [{"content": {"parts": [{"text": "هلا والله"}]}}]}]
    assert asyncio.run(llm.reply(SALON, "97150005", "السلام عليكم")) == "هلا والله"
    assert len(seen) == 2 and {h for h, _ in seen} == {"generativelanguage.googleapis.com"}


class FakeClaude:
    """Stands in for anthropic.AsyncAnthropic: plays back scripted responses, records requests."""
    def __init__(self, script, seen):
        from types import SimpleNamespace as NS
        self.NS, self.script, self.seen = NS, script, seen
        self.messages = NS(create=self._create)
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kw):
        self.seen.append(kw)
        kind, payload = self.script.pop(0)
        NS = self.NS
        if kind == "tool":
            name, args = payload
            return NS(stop_reason="tool_use", content=[NS(type="tool_use", id="tu1", name=name, input=args)])
        return NS(stop_reason="end_turn", content=[NS(type="text", text=payload)])


def claude(monkeypatch, script):
    import anthropic
    seen = []
    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda **_: FakeClaude(script, seen))
    monkeypatch.setattr(llm, "ANTHROPIC_KEY", "sk-test")
    monkeypatch.setattr(llm, "CLAUDE_EFFORT", "low")
    return seen


def test_claude_primary_books_with_tools(net, monkeypatch):
    monkeypatch.setattr(llm, "GEMINI_KEY", "")
    monkeypatch.setattr(llm, "OPENAI_BASE", "")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "claude")
    monkeypatch.setattr(llm, "CLAUDE_MODEL", "claude-haiku-5-5")
    day = next_monday()
    seen = claude(monkeypatch, [
        ("tool", ("book_appointment", {"customer_name": "Mona", "date": day, "time": "17:00", "service": "pedicure"})),
        ("text", "تم، حجزتلج الاثنين ٥ العصر"),
    ])
    out = asyncio.run(llm.reply(SALON, "97150101", "ابي باديكير الاثنين ٥ العصر، اسمي منى"))
    assert out == "تم، حجزتلج الاثنين ٥ العصر"
    assert seen[0]["model"] == "claude-haiku-5-5" and seen[0]["output_config"] == {"effort": "low"}
    assert {t["name"] for t in seen[0]["tools"]} >= {"book_appointment"} and "fallbacks" not in seen[0]
    assert seen[0]["tools"][0]["input_schema"]["type"] == "object"
    last = seen[1]["messages"][-1]["content"][0]
    assert last["type"] == "tool_result" and last["tool_use_id"] == "tu1" and json.loads(last["content"])["ok"]
    assert [b["start"] for b in store.bookings_on(day)] == ["17:00"]


def test_sonnet_uses_server_side_fallback(net, monkeypatch):
    monkeypatch.setattr(llm, "GEMINI_KEY", "")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "claude")
    monkeypatch.setattr(llm, "CLAUDE_MODEL", "claude-sonnet-5-5")
    seen = claude(monkeypatch, [("text", "هلا والله")])
    assert asyncio.run(llm.reply(SALON, "97150102", "هلا")) == "هلا والله"
    assert seen[0]["fallbacks"] == "default" and seen[0]["betas"] == ["server-side-fallback-2026-07-01"]


def test_claude_backs_up_gemini(net, monkeypatch):
    routes, _ = net
    monkeypatch.setattr(llm, "GEMINI_KEY", "g-key")
    monkeypatch.setattr(llm, "OPENAI_BASE", "")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "gemini")
    routes["generativelanguage.googleapis.com"] = [429, 429]
    claude(monkeypatch, [("text", "Hi! How can I help?")])
    assert asyncio.run(llm.reply(SALON, "97150103", "hi")) == "Hi! How can I help?"


def test_no_emoji_client_gets_none(net, monkeypatch):
    monkeypatch.setattr(llm, "GEMINI_KEY", "")
    monkeypatch.setattr(llm, "OPENAI_BASE", "")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "claude")
    claude(monkeypatch, [("text", "تم الحجز ✅ المندوب بيتصل عليك 👍\n\nأرسل اللوكيشن 📍")])
    out = asyncio.run(llm.reply({**SALON, "no_emoji": True}, "97150104", "هلا"))
    assert out == "تم الحجز المندوب بيتصل عليك\n\nأرسل اللوكيشن"


def test_photos_are_always_thanked_first(net, monkeypatch):
    monkeypatch.setattr(llm, "GEMINI_KEY", "")
    monkeypatch.setattr(llm, "OPENAI_BASE", "")
    monkeypatch.setattr(llm, "LLM_PRIMARY", "claude")
    claude(monkeypatch, [("text", "تحب نحجز لك معاينة مجانية؟")])
    biz = {**SALON, "media_thanks": {"ar": "وصلت الصور، مشكور.", "en": "Got the photos, thanks."}}
    out = asyncio.run(llm.reply(biz, "97150105", "[customer sent a non-text message: image]"))
    assert out == "وصلت الصور، مشكور.\n\nتحب نحجز لك معاينة مجانية؟"


def test_flow_dialect_and_location_need_real_evidence():
    import flow
    egy = [("user", "سلام عليكم"), ("model", "وعليكم السلام"), ("user", "عايز أنقل عفش من الخالدية")]
    assert flow.dialect_of(egy) == "egyptian"
    assert flow.dialect_of([("user", "ابي انقل الحين")]) == "gulf"
    assert flow.dialect_of([("user", "hi I need movers")]) == "english"
    steps = {"steps": [{"id": "location", "evidence": r"location pin|maps\.", "ask": {"gulf": "loc?"}}]}
    assert flow.next_step(steps, {"location": "الخالدية"}, [], egy)["id"] == "location"
    pin = egy + [("user", "[customer shared their location pin: https://maps.google.com/?q=1,2]")]
    assert flow.next_step(steps, {"location": "pin"}, [], pin) is None


def test_flow_survey_yes_in_any_words():
    import flow
    steps = {"steps": [{"id": "survey", "ask": {"gulf": "s?"}}, {"id": "time", "after": ["survey"], "ask": {"gulf": "t?"}}]}
    assert flow.next_step(steps, {"survey": "تمام"}, ["survey"])["id"] == "time"
    assert flow.next_step(steps, {"survey": "لا شكرا"}, ["survey"]) is None



def test_flow_treats_quote_marks_as_not_said():
    import flow
    steps = {"steps": [{"id": "route", "ask": {"gulf": "r?"}}, {"id": "survey", "ask": {"gulf": "s?"}},
                       {"id": "location", "after": ["survey"], "ask": {"gulf": "l?"}}]}
    facts = {k: flow._clean(v) for k, v in {"route": '""', "survey": "unknown", "location": '""'}.items()}
    assert flow.next_step(steps, facts, [])["id"] == "route"
