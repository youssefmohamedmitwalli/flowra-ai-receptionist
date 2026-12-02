"""Dialect test suite: real chats against the real AI, checked by rules, written to a report.

Run before a client goes live and after every prompt change:
    python -m evals.run                                   # generic chats on Flowra + demo-business chats
    python -m evals.run --biz businesses/newclient.json   # generic chats on a new client's business file
    python -m evals.run --only egyptian                   # just the chats whose id contains "egyptian"
    python -m evals.run --resume                          # skip chats that already passed (free-tier days)
    python -m evals.run --model gemini-3.6-flash          # use another model (free quota is per model)

A full run is ~50 AI requests. The free tier allows 20 a day per model, so without billing run it with
--resume over a few days or models: when the quota runs out it stops, and the next run carries on.
Writes evals/report.md with every transcript and problem. Exit code 1 if anything failed.
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
import time

from dotenv import load_dotenv

load_dotenv()
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "eval.db")   # never touch real chats

import booking  # noqa: E402
import llm  # noqa: E402
import store  # noqa: E402
from evals import checks  # noqa: E402
from evals.scenarios import EXTREME, GENERIC, SPECIFIC  # noqa: E402
import whatsapp  # noqa: E402

FALLBACKS = {llm._fallback(t, k) for t in ("hi", "هلا") for k in ("busy", "unclear", "hello")}


def expected_language(sc, last):
    if last and sc.get("lang_last"):
        return sc["lang_last"]
    return "english" if sc["dialect"] == "english" else "arabic"


async def run_one(sc, biz, pause):
    user = f"eval-{sc['id']}-{int(time.time() * 1000)}"
    channel = sc.get("channel", "whatsapp")
    handoffs, transcript, problems = [], [], []
    for i, text in enumerate(sc["turns"]):
        last = i == len(sc["turns"]) - 1
        reply = await llm.reply(biz, user, text, channel=channel,
                                on_handoff=lambda _p, r: handoffs.append(r))
        reply = "\n\n".join(whatsapp.split_human(reply))   # exactly what the customer would see
        transcript.append((text, reply))
        if reply in FALLBACKS:
            return transcript, ["AI unavailable (quota or network): got the fallback reply"], True
        turn = ([] if sc.get("lang_any") else checks.check_language(reply, expected_language(sc, last)))
        turn = (turn
                + checks.check_human_style(reply) + checks.check_no_leaks(reply)
                + checks.check_prices(reply, biz))
        if not (sc.get("lang_last") and last):
            turn += checks.check_dialect(reply, sc["dialect"])
        if reply.count("?") + reply.count("؟") > 1:
            turn.append("more than one question in one reply")
        if sc.get("expect_any") and last and not any(w in reply for w in sc["expect_any"]):
            turn.append(f"expected one of {sc['expect_any']}")
        if sc.get("bot_question") and last:
            turn += checks.check_bot_question(reply)
        problems += [f"turn {i + 1}: {p}" for p in turn]
        await asyncio.sleep(pause)
    human = [h for h in handoffs if not h.startswith("NEW ")]
    if sc.get("handoff") and not human:
        problems.append("expected a human handoff (notify_owner) but none happened")
    return transcript, problems, False


def plan(args):
    if args.extreme:
        items = [(sc, "businesses/movers_demo.json") for sc in EXTREME]
    elif args.biz:
        items = [(sc, args.biz) for sc in GENERIC]
    else:
        items = [(sc, "businesses/flowra.json") for sc in GENERIC]
        items += [(sc, f"businesses/{sc['biz']}.json") for sc in SPECIFIC]
    if args.only:
        items = [(sc, b) for sc, b in items if args.only in sc["id"]]
    return items


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--biz", help="run the generic chats against this business file")
    ap.add_argument("--only", help="only chats whose id contains this text")
    ap.add_argument("--pause", type=float, default=1.0, help="seconds between messages")
    ap.add_argument("--out", default="evals/report.md")
    ap.add_argument("--resume", action="store_true", help="skip chats that passed in earlier runs")
    ap.add_argument("--extreme", action="store_true", help="hard movers chats on Sahra Movers")
    ap.add_argument("--claude", help="test only this Claude model, e.g. claude-haiku-5-5 or claude-sonnet-5-5")
    ap.add_argument("--model", help="Gemini model to test with, e.g. gemini-3.6-flash")
    args = ap.parse_args()
    global TAG
    if args.claude:
        if not llm.ANTHROPIC_KEY:
            sys.exit("ANTHROPIC_API_KEY is not set.")
        llm.LLM_PRIMARY, llm.CLAUDE_MODEL = "claude", args.claude
        llm.GEMINI_KEY = llm.OPENAI_BASE = ""   # Claude only, so the comparison is fair
        TAG = args.claude
    elif not llm.GEMINI_KEY:
        sys.exit("GEMINI_API_KEY is not set: the suite needs the real AI.")
    if args.model:
        llm._model_cache["name"] = args.model
    store.init()
    items = plan(args)
    passed = load_passed() if args.resume else {}
    skipped = [(sc, p) for sc, p in items if key(sc, p) in passed]
    items = [(sc, p) for sc, p in items if key(sc, p) not in passed]
    if skipped:
        print(f"Skipping {len(skipped)} chats that already passed.")
    results, bizs = [], {}
    for n, (sc, path) in enumerate(items, 1):
        biz = bizs.setdefault(path, booking.load_business(path))
        transcript, problems, broken = await run_one(sc, biz, args.pause)
        status = "ERROR" if broken else ("FAIL" if problems else "PASS")
        print(f"[{n}/{len(items)}] {status:5} {sc['id']} ({biz['name']})", flush=True)
        for p in problems:
            print("        -", p, flush=True)
        results.append((sc, biz, status, transcript, problems))
        if status == "PASS":
            passed[key(sc, path)] = llm._model_cache["name"]
            save_passed(passed)
        if broken:
            print("Stopping: the AI is not answering. Check ai_errors.log.", flush=True)
            break
    write_report(args.out, results)
    counts = {s: sum(r[2] == s for r in results) for s in ("PASS", "FAIL", "ERROR")}
    left = len(items) - len(results)
    print(f"\n{counts['PASS']} passed, {counts['FAIL']} failed, {counts['ERROR']} errors"
          + (f", {left} not run yet" if left else "") + (f" ({len(skipped)} passed earlier)" if skipped else "")
          + f" -> {args.out}")
    sys.exit(0 if counts["PASS"] == len(items) else 1)


PASSED_FILE = "evals/passed.json"


TAG = ""


def key(sc, path):
    return f"{sc['id']}@{path}" + (f"@{TAG}" if TAG else "")


def load_passed():
    try:
        with open(PASSED_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_passed(passed):
    with open(PASSED_FILE, "w", encoding="utf-8") as f:
        json.dump(passed, f, indent=1)


def write_report(path, results):
    lines = ["# Dialect test report", "", time.strftime("Run: %Y-%m-%d %H:%M"), "",
             "| Chat | Business | Dialect | Result |", "|---|---|---|---|"]
    lines += [f"| {sc['id']} | {biz['name']} | {sc['dialect']} | {status} |" for sc, biz, status, *_ in results]
    for sc, biz, status, transcript, problems in results:
        lines += ["", f"## {sc['id']} — {status}", f"{biz['name']} · {sc.get('channel', 'whatsapp')} · {sc['dialect']}", ""]
        lines += [f"- ⚠️ {p}" for p in problems] + ([""] if problems else [])
        for said, reply in transcript:
            lines += [f"**Customer:** {said}", "", "**Assistant:**", ""]
            lines += [f"> {line}" if line else ">" for line in reply.splitlines()] + [""]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
