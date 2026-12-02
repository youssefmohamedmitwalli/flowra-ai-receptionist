"""SQLite storage: chat history, bookings, processed message ids.

Every client has its own database file. `use(path)` picks the file for the current
request; code that runs outside it uses DB_PATH.
"""
import contextlib
import contextvars
import os
import re
import sqlite3
import threading
import time

DB_PATH = os.getenv("DB_PATH", "receptionist.db")
_lock = threading.Lock()
_current = contextvars.ContextVar("db_path", default=None)
_ready = set()


def path():
    return _current.get() or DB_PATH


@contextlib.contextmanager
def use(db_path):
    """Run the block against this client's database."""
    token = _current.set(db_path)
    try:
        init()
        yield
    finally:
        _current.reset(token)


def _conn():
    c = sqlite3.connect(path(), check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def init():
    if path() in _ready:
        return
    d = os.path.dirname(path())
    if d:
        os.makedirs(d, exist_ok=True)
    with _lock, _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user TEXT, role TEXT, text TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS bookings(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT, name TEXT, service_id TEXT,
                date TEXT, start TEXT, end TEXT,
                status TEXT DEFAULT 'confirmed', created REAL, address TEXT);
            CREATE TABLE IF NOT EXISTS paused(phone TEXT PRIMARY KEY, until REAL);
            CREATE TABLE IF NOT EXISTS seen(msg_id TEXT PRIMARY KEY, ts REAL);
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS leads(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT, data TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS owner_examples(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer TEXT, customer_text TEXT, owner_text TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS handoffs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT, reason TEXT, ts REAL);
            """
        )
        cols = [r[1] for r in c.execute("PRAGMA table_info(bookings)")]
        if "address" not in cols:
            c.execute("ALTER TABLE bookings ADD COLUMN address TEXT")
    _ready.add(path())


# ---- chat history -------------------------------------------------------
def add_message(user, role, text):
    with _lock, _conn() as c:
        c.execute("INSERT INTO messages(user, role, text, ts) VALUES (?,?,?,?)",
                  (user, role, text, time.time()))


def history(user, limit=20):
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT role, text FROM messages WHERE user=? ORDER BY id DESC LIMIT ?",
            (user, limit)).fetchall()
    rows = list(reversed(rows))
    # Gemini needs the conversation to start with a user turn
    while rows and rows[0]["role"] != "user":
        rows.pop(0)
    return [(r["role"], r["text"]) for r in rows]


def reset_user(user):
    with _lock, _conn() as c:
        c.execute("DELETE FROM messages WHERE user=?", (user,))
        c.execute("DELETE FROM kv WHERE k IN (?, ?)", ("flow_asked:" + user, "flow_on:" + user))


def owner_talked(phone):
    """True once the owner has typed to this number himself: it is his chat (friend, staff, his customer)."""
    with _lock, _conn() as c:
        return bool(c.execute("SELECT 1 FROM kv WHERE k=? AND v='1'", ("owner_chat:" + phone,)).fetchone()
                    or c.execute("SELECT 1 FROM owner_examples WHERE customer=? LIMIT 1", (phone,)).fetchone())


def forget_chat(phone):
    """A test chat: wipe its messages, details, bookings, the owner replies learned from it, and its pause."""
    with _lock, _conn() as c:
        c.execute("DELETE FROM messages WHERE user=?", (phone,))
        c.execute("DELETE FROM leads WHERE phone=?", (phone,))
        c.execute("DELETE FROM bookings WHERE phone=?", (phone,))
        n = c.execute("DELETE FROM owner_examples WHERE customer=?", (phone,)).rowcount
        c.execute("DELETE FROM paused WHERE phone=?", (phone,))
        c.execute("DELETE FROM kv WHERE k IN (?, ?, ?)", ("flow_asked:" + phone, "flow_on:" + phone, "owner_chat:" + phone))
    return n


# ---- bookings -----------------------------------------------------------
def bookings_on(date):
    with _lock, _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM bookings WHERE date=? AND status='confirmed'", (date,))]


def add_booking(phone, name, service_id, date, start, end, address=None):
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO bookings(phone, name, service_id, date, start, end, created, address) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (phone, name, service_id, date, start, end, time.time(), address))
        return cur.lastrowid


def bookings_for(phone, from_date):
    with _lock, _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM bookings WHERE phone=? AND status='confirmed' AND date>=? "
            "ORDER BY date, start", (phone, from_date))]


def cancel_booking(booking_id, phone):
    with _lock, _conn() as c:
        cur = c.execute(
            "UPDATE bookings SET status='cancelled' WHERE id=? AND phone=? AND status='confirmed'",
            (booking_id, phone))
        return cur.rowcount > 0


def all_bookings(limit=200):
    with _lock, _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM bookings ORDER BY date DESC, start DESC LIMIT ?", (limit,))]


# ---- misc ---------------------------------------------------------------
def seen_before(msg_id):
    """True if this WhatsApp message id was already processed (Meta retries webhooks)."""
    with _lock, _conn() as c:
        try:
            c.execute("INSERT INTO seen(msg_id, ts) VALUES (?,?)", (msg_id, time.time()))
            return False
        except sqlite3.IntegrityError:
            return True


def add_lead(phone, data: dict):
    import json
    with _lock, _conn() as c:
        cur = c.execute("INSERT INTO leads(phone, data, ts) VALUES (?,?,?)",
                        (phone, json.dumps(data, ensure_ascii=False), time.time()))
        return cur.lastrowid


def upsert_lead(phone, data: dict, window_hours=24):
    """One open quote request per customer: update it if it's recent, else create one."""
    import json
    clean = {k: str(v)[:200] for k, v in data.items() if v}
    with _lock, _conn() as c:
        row = c.execute("SELECT id, data FROM leads WHERE phone=? AND ts>? ORDER BY id DESC LIMIT 1",
                        (phone, time.time() - window_hours * 3600)).fetchone()
        if row:
            merged = {**json.loads(row["data"]), **clean}
            c.execute("UPDATE leads SET data=?, ts=? WHERE id=?",
                      (json.dumps(merged, ensure_ascii=False), time.time(), row["id"]))
            return row["id"], False, merged
        cur = c.execute("INSERT INTO leads(phone, data, ts) VALUES (?,?,?)",
                        (phone, json.dumps(clean, ensure_ascii=False), time.time()))
        return cur.lastrowid, True, clean


def latest_lead(phone):
    """The newest quote-request details for this customer, or {}."""
    import json
    with _lock, _conn() as c:
        row = c.execute("SELECT data FROM leads WHERE phone=? ORDER BY id DESC LIMIT 1", (phone,)).fetchone()
    return json.loads(row["data"]) if row else {}


def all_leads(limit=100):
    import json
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,))]
    for r in rows:
        r["data"] = json.loads(r["data"])
    return rows


def pause(phone, hours=12):
    """A human replied in this chat: keep the AI quiet here for a while."""
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO paused(phone, until) VALUES (?,?)",
                  (phone, time.time() + hours * 3600))


def is_paused(phone):
    with _lock, _conn() as c:
        row = c.execute("SELECT until FROM paused WHERE phone=?", (phone,)).fetchone()
    return bool(row and row["until"] > time.time())


# ---- daily report ----------------------------------------------------------
def since(table, ts):
    """Rows of bookings / leads / handoffs created after ts (unix time), oldest first."""
    import json
    col = {"bookings": "created", "leads": "ts", "handoffs": "ts"}[table]
    with _lock, _conn() as c:
        rows = [dict(r) for r in c.execute(f"SELECT * FROM {table} WHERE {col} > ? ORDER BY id", (ts,))]
    for r in rows:
        if table == "leads":
            r["data"] = json.loads(r["data"])
    return rows


def get_kv(k, default=None):
    with _lock, _conn() as c:
        row = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def set_kv(k, v):
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)", (k, str(v)))


# ---- learning from the owner ---------------------------------------------
def learn_owner_reply(customer, text):
    """The owner answered this customer by hand: keep it in the chat history (so the AI knows
    what was said) and as an example of how the owner talks, next to the message it answered."""
    text = (text or "").strip()
    if not text:
        return
    with _lock, _conn() as c:
        row = c.execute("SELECT text FROM messages WHERE user=? AND role='user' ORDER BY id DESC LIMIT 1",
                        (customer,)).fetchone()
        c.execute("INSERT INTO messages(user, role, text, ts) VALUES (?,?,?,?)",
                  (customer, "model", text, time.time()))
        if len(text) >= 3:
            c.execute("INSERT INTO owner_examples(customer, customer_text, owner_text, ts) VALUES (?,?,?,?)",
                      (customer, (row["text"] if row else "")[:300], text[:400], time.time()))


def add_owner_example(customer_text, owner_text):
    """An example from an imported chat (not added to any chat history)."""
    with _lock, _conn() as c:
        c.execute("INSERT INTO owner_examples(customer, customer_text, owner_text, ts) VALUES (?,?,?,?)",
                  ("import", (customer_text or "")[:300], owner_text[:400], time.time()))


# Owner replies holding someone's details: phone/account numbers, links, map pins, emails, IBANs.
# The AI must never see them as examples or it could repeat them to another customer.
_PRIVATE = re.compile(r"(?:[0-9\u0660-\u0669][\s-]?){6,}|https?://|www\.|\S+@\S+\.|°|iban|رقم الحساب|"
                      r"thank you for contacting", re.I)


def teachable(owner_text):
    return not _PRIVATE.search(owner_text or "")


def owner_examples(limit=12, recent=7):
    """Examples of the owner's replies: the newest few plus a random mix of older ones
    (so hundreds of imported chats all get a chance), as [(customer said, owner replied)].
    Replies with private details are skipped."""
    with _lock, _conn() as c:
        new = [r for r in c.execute("SELECT id, customer_text, owner_text FROM owner_examples "
                                    "ORDER BY id DESC LIMIT ?", (recent * 5,)) if teachable(r["owner_text"])][:recent]
        ids = [r["id"] for r in new] or [-1]
        old = [r for r in c.execute(f"SELECT id, customer_text, owner_text FROM owner_examples WHERE id NOT IN "
                                    f"({','.join('?' * len(ids))}) ORDER BY RANDOM() LIMIT ?",
                                    (*ids, (limit - len(new)) * 5)) if teachable(r["owner_text"])][:limit - len(new)]
    rows = sorted(new + old, key=lambda r: r["id"])
    return [(r["customer_text"], r["owner_text"]) for r in rows]


def add_handoff(phone, reason):
    with _lock, _conn() as c:
        c.execute("INSERT INTO handoffs(phone, reason, ts) VALUES (?,?,?)",
                  (phone, reason, time.time()))


def all_handoffs(limit=100):
    with _lock, _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM handoffs ORDER BY id DESC LIMIT ?", (limit,))]
