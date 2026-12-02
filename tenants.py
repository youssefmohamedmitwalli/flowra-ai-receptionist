"""Clients (tenants): one server answers for many businesses.

Each client has its own business file, its own WhatsApp number / Instagram account,
its own owner for alerts and its own database file, so no client ever sees another's chats.

Clients are listed in TENANTS_FILE (default tenants.json, kept out of git because it holds tokens).
A value written as "$NAME" is read from the environment variable NAME, so tokens can live in
Render's settings instead of the file. Without a tenants file the server runs one client from the
old single-business settings (BUSINESS_FILE, WHATSAPP_*, INSTAGRAM_*, OWNER_WHATSAPP, AI_MODE).
"""
import json
import os
import re
from dataclasses import dataclass, field

import booking

TENANTS_FILE = os.getenv("TENANTS_FILE", "tenants.json")
DB_PATH = os.getenv("DB_PATH", "receptionist.db")
DATA_DIR = os.getenv("DATA_DIR", os.path.dirname(DB_PATH) or ".")


@dataclass
class Tenant:
    id: str
    biz: dict
    db_path: str
    owner_whatsapp: str = ""
    ai_mode: str = "always"            # "always" or "after_hours"
    admin_key: str = ""                # lets this client open their own /admin
    whatsapp: dict = field(default_factory=dict)   # phone_number_id, token
    instagram: dict = field(default_factory=dict)  # account_id, token
    daily_email: dict = field(default_factory=dict)  # to, at ("21:00", the business's time)


_by_id: dict = {}
_by_wa: dict = {}
_by_ig: dict = {}


def _env(value):
    """'$NAME' -> os.environ['NAME']; anything else unchanged."""
    if isinstance(value, str) and value.startswith("$"):
        return os.getenv(value[1:], "")
    return value or ""


def _resolve(d):
    return {k: _env(v) for k, v in (d or {}).items()}


def _from_env():
    return Tenant(
        id="default",
        biz=booking.load_business(),
        db_path=DB_PATH,
        owner_whatsapp=os.getenv("OWNER_WHATSAPP", ""),
        ai_mode=os.getenv("AI_MODE", "always"),
        whatsapp={"phone_number_id": os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
                  "token": os.getenv("WHATSAPP_TOKEN", "")},
        instagram={"account_id": os.getenv("INSTAGRAM_ACCOUNT_ID", ""),
                   "token": os.getenv("INSTAGRAM_TOKEN", "")},
    )


def _from_entry(e):
    tid = str(e["id"])
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", tid):
        raise ValueError(f"tenant id {tid!r}: use lowercase letters, digits, - or _")
    return Tenant(
        id=tid,
        biz=booking.load_business(e["business_file"]),
        db_path=e.get("db_path") or os.path.join(DATA_DIR, f"{tid}.db"),
        owner_whatsapp=_env(e.get("owner_whatsapp")),
        ai_mode=e.get("ai_mode", "always"),
        admin_key=_env(e.get("admin_key")),
        whatsapp=_resolve(e.get("whatsapp")),
        instagram=_resolve(e.get("instagram")),
        daily_email=_resolve(e.get("daily_email")),
    )


def load(path=None):
    """(Re)load all clients. Called once at startup."""
    path = path or TENANTS_FILE
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            items = [_from_entry(e) for e in json.load(f)["tenants"]]
    else:
        items = [_from_env()]
    _by_id.clear(); _by_wa.clear(); _by_ig.clear()
    for t in items:
        if t.id in _by_id:
            raise ValueError(f"duplicate tenant id {t.id}")
        _by_id[t.id] = t
        if t.whatsapp.get("phone_number_id"):
            _by_wa[t.whatsapp["phone_number_id"]] = t
        if t.instagram.get("account_id"):
            _by_ig[t.instagram["account_id"]] = t
    return items


def all_tenants():
    return list(_by_id.values())


def get(tid):
    return _by_id.get(tid)


def default():
    """The first client: used by the QR bridge and when no client is named."""
    return next(iter(_by_id.values()))


def by_whatsapp(phone_number_id):
    return _by_wa.get(phone_number_id)


def by_instagram(account_id):
    return _by_ig.get(account_id)
