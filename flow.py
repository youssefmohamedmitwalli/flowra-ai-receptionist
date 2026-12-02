"""Keeps a business's question script on track.

The AI alone forgets which questions it already asked and jumps ahead. So before each reply a quick,
cheap Claude call reads the chat and pulls out what the customer already told us (one field per step)
and their dialect; the server then tells the replying AI the ONE next question, in that dialect.
The server also remembers which steps it already asked, so nothing is ever asked twice.
"""
import json
import os
import re

EXTRACT_MODEL = os.getenv("FLOW_MODEL", "claude-haiku-5-5")
DIALECTS = ("gulf", "egyptian", "levantine", "english")


def _transcript(history):
    who = {"user": "Customer", "model": "Business"}
    return "\n".join(f"{who.get(r, r)}: {t}" for r, t in history[-40:])


async def extract(flow, history, api_key):
    """{field: what the customer said or ""} plus on_topic. None if it failed."""
    import anthropic
    props = {s["id"]: {"type": "string", "description": s["field"] + ' Write it as the customer said it; "" if not said yet.'}
             for s in flow["steps"]}
    props["on_topic"] = {"type": "boolean", "description": flow["topic"]}
    tool = {"name": "chat_facts", "description": "Facts the customer already gave in this chat.",
            "input_schema": {"type": "object", "properties": props, "required": list(props)}}
    prompt = ("Read this WhatsApp chat between a customer and a business and fill in what the CUSTOMER "
              "already said. Only facts really in the chat, never guesses.\n\n" + _transcript(history))
    try:
        client = anthropic.AsyncAnthropic(api_key=api_key, timeout=10.0, max_retries=1)
        r = await client.messages.create(model=EXTRACT_MODEL, max_tokens=600, tools=[tool],
                                         tool_choice={"type": "tool", "name": "chat_facts"},
                                         messages=[{"role": "user", "content": prompt}])
        facts = next(b.input for b in r.content if b.type == "tool_use")
        return {k: _clean(v) for k, v in facts.items()}
    except Exception as e:  # never block a reply because of the tracker
        print("flow tracker failed:", repr(e)[:200])
        return None


_MARKERS = {
    "egyptian": r"عايز|عاوز|عايزة|دلوقتي|دلوقت|إزاي|ازاي|كده|كدا|أوض|اوض|اوضه|أوضة|مش |فين|منين|بتاع|امتى|إمتى|إيه|ايه|حضرتك|هبعت|معلش|خالص|بقى|عشان كده",
    "gulf": r"\bابي\b|\bأبي\b|ابغى|أبغى|ابغي|الحين|باكر|وايد|شلون|هني|زين|حق |عقب|يبا|يبي|تبي",
    "levantine": r"بدي|بدنا|هلق|هلأ|منيح|كتير|تكرم|شو بدك|ليش|هيك",
}


def dialect_of(history):
    """The customer's dialect from marker words in their own messages; English if they write Latin."""
    text = " ".join(t for r, t in history if r == "user" and not t.startswith("[customer"))
    counts = {d: len(re.findall(p, text)) for d, p in _MARKERS.items()}
    best = max(counts, key=counts.get)
    if counts[best]:
        return best
    latin, arabic = len(re.findall(r"[A-Za-z]", text)), len(re.findall(r"[\u0600-\u06FF]", text))
    return "english" if latin > arabic else "gulf"


def _evidence(step, history):
    """Steps with 'evidence' (a regex) only count as answered when a customer message matches it."""
    rx = step.get("evidence")
    return not rx or any(r == "user" and re.search(rx, t, re.I) for r, t in history)


_NO = re.compile(r"^\s*(no|nope|not now|later|لا|لأ|مش|ما ابي|ما أبي|مو|بعدين)\b", re.I)


_EMPTY = {"", '""', "''", "none", "null", "unknown", "n/a", "na", "-", "not said", "not yet", "غير معروف", "لا يوجد"}


def _clean(v):
    """The model sometimes writes '""' or 'unknown' for 'not said': make those really empty."""
    if isinstance(v, str):
        v = v.strip().strip('"').strip("'").strip()
        return "" if v.lower() in _EMPTY else v
    return v


def _applies(step, facts):
    """A step with only_if = {field: [words]} is asked only when that field holds one of the words;
    after = [field] means that field must be answered and not a no (e.g. the survey accepted)."""
    for f in step.get("after", []):
        v = str(facts.get(f, "")).strip()
        if not v or _NO.match(v):
            return False
    cond = step.get("only_if")
    if not cond:
        return True
    return any(any(w in str(facts.get(f, "")).lower() for w in words) for f, words in cond.items())


def _declined(step, facts):
    return any(_NO.match(str(facts.get(f, ""))) for f in step.get("skip_if_declined", []))


def next_step(flow, facts, asked, history=()):
    """The first step not answered, not asked before, and applying to this customer (None = all done)."""
    for s in flow["steps"]:
        answered = str(facts.get(s["id"], "")).strip() and _evidence(s, history)
        if (answered or asked.count(s["id"]) >= s.get("max_asks", 1)
                or not _applies(s, facts) or _declined(s, facts)):
            continue
        return s
    return None


async def next_instruction(biz, phone, api_key):
    """The prompt section that tells the AI which single question comes next ('' = no script now)."""
    import store
    flow, history = biz.get("flow"), store.history(phone)
    if not (flow and api_key and history):
        return ""
    facts = await extract(flow, history, api_key)
    if facts is None:
        return ""
    if not (store.get_kv("flow_on:" + phone) == "1" or facts.get("on_topic")):
        return ""
    store.set_kv("flow_on:" + phone, "1")   # once it is a moving chat, it stays one
    asked = json.loads(store.get_kv("flow_asked:" + phone) or "[]")
    step = next_step(flow, facts, asked, history)
    known = "; ".join(f"{s['id']}: {facts[s['id']]}" for s in flow["steps"]
                      if str(facts.get(s["id"], "")).strip() and _evidence(s, history))
    head = f"\n# WHAT THE CUSTOMER ALREADY TOLD US (never ask these again)\n{known or 'nothing yet'}\n"
    if not step:
        return head + "\n# NEXT STEP\nEvery step is done. Don't ask more questions; just answer what the customer says.\n"
    store.set_kv("flow_asked:" + phone, json.dumps(asked + [step["id"]]))
    dialect = dialect_of(history)
    ask = step["ask"].get(dialect) or step["ask"]["gulf"]
    return (head + "\n# NEXT STEP (decided by the server from the chat, you MUST follow it)\n"
            f"Reply ONLY in {dialect} words (no words from other dialects). First answer anything the customer just said, briefly. Then end with exactly this "
            f"one question: «{ask}» {step.get('note', '')}\n"
            "Ask nothing else and never jump to later steps (no survey offer, times, name or location before the "
            "server says so).\n")
