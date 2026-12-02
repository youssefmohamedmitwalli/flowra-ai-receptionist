"""Teach the AI from the owner's past WhatsApp chats.

On the phone: WhatsApp Business -> open a chat -> ⋮ / contact name -> Export chat -> Without media.
Put the .txt (or .zip) files in data/imports/<client>/ and run:

    .venv/bin/python import_chats.py movers_demo

The owner's replies (the business's own messages) are saved with the customer message before them,
as examples of how the owner talks. The AI copies the style, never prices or promises.
"""
import glob
import io
import os
import re
import sys
import zipfile

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("DATA_DIR", "data")
os.environ.setdefault("TENANTS_FILE", "tenants.json")

import store  # noqa: E402
import tenants  # noqa: E402

# iPhone: "[23/10/2026, 10:15:03 PM] Name: text"   Android: "23/10/2026, 22:15 - Name: text"
LINE = re.compile(r"^‎?\[?(\d{1,2}[/.]\d{1,2}[/.]\d{2,4}),? (\d{1,2}:\d{2}(?::\d{2})?(?:\s?[APap][Mm])?)\]?(?: -)? ([^:]{1,60}): (.*)$")
MEDIA = ("omitted", "<Media", "<الوسائط", "تم استبعاد")   # photo/video/voice the export left out
SKIP = ("This message was deleted", "تم حذف هذه الرسالة", "Messages and calls are end-to-end",
        "الرسائل والمكالمات مشفرة", "missed voice call", "Missed video call", "null")


def read_texts(path):
    if path.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            return [z.read(n).decode("utf-8", "ignore") for n in z.namelist() if n.endswith(".txt")]
    return [open(path, encoding="utf-8", errors="ignore").read()]


def parse(text):
    """[(sender, message)] with multi-line messages joined."""
    out = []
    for raw in io.StringIO(text):
        line = raw.rstrip("\n").replace(" ", " ")
        m = LINE.match(line)
        if m:
            out.append([m.group(3).strip(), m.group(4).strip()])
        elif out and line.strip():
            out[-1][1] += "\n" + line.strip()
    out = [(s, "[customer sent a photo/video]" if any(k.lower() in t.lower() for k in MEDIA) else t) for s, t in out]
    return [(s, t) for s, t in out if t and not any(k.lower() in t.lower() for k in SKIP)]


def owner_name(messages, hint=""):
    """The business is the sender who wrote most often, unless a name was given."""
    senders = {}
    for s, _ in messages:
        senders[s] = senders.get(s, 0) + 1
    if hint:
        for s in senders:
            if hint in s:
                return s
    return max(senders, key=senders.get) if senders else ""


def pairs(messages, owner):
    """(customer said, owner replied): consecutive messages from each side are joined."""
    out, last_customer, reply = [], "", []
    for s, t in messages + [("", "")]:
        if s == owner:
            reply.append(t)
            continue
        if reply:
            out.append((last_customer, "\n".join(reply)))
            reply, last_customer = [], ""
        if s:
            last_customer = (last_customer + "\n" + t).strip() if last_customer else t
    return [(c[-300:], o[:400]) for c, o in out if len(o) >= 3]


def learn(chats, db_path, hint=""):
    """chats: [(name, exported text)]. Saves the owner's replies; returns (count, report lines)."""
    chats = [(n, parse(text)) for n, text in chats]
    if not hint and len(chats) > 1:   # the owner is the one sender who is in (almost) every chat
        seen = {}
        for _, msgs in chats:
            for s in {s for s, _ in msgs}:
                seen[s] = seen.get(s, 0) + 1
        hint = max(seen, key=seen.get) if seen else ""
    total, report = 0, []
    with store.use(db_path):
        for name, msgs in chats:
            owner = owner_name(msgs, hint)
            found = [(c, o) for c, o in pairs(msgs, owner) if not o.startswith("[customer sent")]
            for customer, reply in found:
                store.add_owner_example(customer, reply)
            total += len(found)
            report.append(f"{name}: owner = {owner!r}, {len(found)} replies learned")
    return total, report


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    tid, hint = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
    tenants.load()
    t = tenants.get(tid)
    if not t:
        sys.exit(f"unknown client {tid}")
    files = sorted(glob.glob(os.path.join("data", "imports", tid, "*.txt")) +
                   glob.glob(os.path.join("data", "imports", tid, "*.zip")))
    if not files:
        sys.exit(f"no .txt/.zip exports in data/imports/{tid}/")
    chats = [(os.path.basename(f), text) for f in files for text in read_texts(f)]
    total, report = learn(chats, t.db_path, hint)
    for line in report:
        print(line)
    print(f"done: {total} replies from {len(files)} file(s)")


if __name__ == "__main__":
    main()
