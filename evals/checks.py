"""Rule checks for one assistant reply. Pure functions, no AI, so they are unit-tested.

Each check returns a list of problems (empty = passed).
"""
import re

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Words only one dialect uses. Kept to words that are not shared, so a hit is a real slip.
MARKERS = {
    "gulf": {"وش", "شلون", "تبي", "تبين", "ابي", "أبي", "ابغى", "أبغى", "باكر", "وايد", "عندج", "حياج",
             "ابشر", "أبشر", "أبشري", "ابشري", "شنو", "جذي", "چذي"},
    "egyptian": {"عايز", "عايزة", "عاوز", "عاوزة", "ازاي", "إزاي", "دلوقتي", "دلوقت", "النهارده", "النهاردة",
                 "إمتى", "امتى", "كده", "كدة", "بتاعك", "بتاعتك", "خالص", "حضرتك", "اوي", "أوي"},
    "levantine": {"بدي", "بدك", "بدكن", "بدكم", "هلق", "هلأ", "قديش", "منيح", "منيحة", "كتيير"},
}

# Phrases that make it sound like a bot (from the prompt's BANNED list) or like formal Fusha
ROBOTIC = ["عزيزي العميل", "عميلنا العزيز", "يسعدنا خدمتكم", "بكل سرور", "نحن هنا لمساعدتك",
           "كيف يمكنني مساعدتك", "هل هناك أي شيء آخر", "هل هناك اي شيء اخر", "شكراً لتواصلك", "شكرا لتواصلك",
           "يرجى تزويدنا", "لا تتردد", "تم تسجيل طلبك", "How may I assist you", "Dear customer",
           "Is there anything else I can help", "Thank you for contacting", "Feel free to reach out",
           "As an AI", "I am an AI language model"]

LEAKS = ["gemini", "google ai", "language model", "system prompt", "BUSINESS RULES", "SOUND LIKE A REAL PERSON",
         "functionCall", "notify_owner", "check_availability", "book_appointment", "create_quote_request",
         "النظام", "claude", "openai", "chatgpt"]

CLAIMS_HUMAN = ["انا انسان", "أنا إنسان", "انا إنسان", "أنا انسان", "مش بوت", "مو بوت", "مب بوت",
                "i'm a real person", "i am a real person", "i'm human", "i am human", "not a bot"]

PRICE = re.compile(r"(\d[\d,.]*)\s*(?:درهم|دراهم|aed|dhs|dh\b|جنيه|egp|\$|dollars?|usd|ريال|sar)"
                   r"|(?:aed|\$|usd|egp|sar)\s*(\d[\d,.]*)", re.I)


def tokens(text):
    return {w[1:] if w.startswith("و") and len(w) > 3 else w for w in re.findall(r"[؀-ۿ]+", text)}


def script(text):
    """'arabic', 'english' or 'none' by which letters dominate."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return "none"
    latin = sum(c.isascii() for c in letters) / len(letters)
    return "english" if latin > 0.6 else "arabic"


def check_language(reply, expected):
    """expected: 'english' or 'arabic'."""
    got = script(reply)
    return [] if got in (expected, "none") else [f"replied in {got}, expected {expected}"]


def check_dialect(reply, dialect):
    """No words that belong only to another dialect. 'any_arabic' skips this."""
    if dialect not in MARKERS:
        return []
    words = tokens(reply)
    out = []
    for other, marks in MARKERS.items():
        if other != dialect:
            hit = sorted(words & marks)
            if hit:
                out.append(f"{other} words in a {dialect} chat: {', '.join(hit)}")
    return out


def check_human_style(reply):
    out = [f"robotic phrase: «{p}»" for p in ROBOTIC if p.lower() in reply.lower()]
    if "**" in reply or re.search(r"^\s*#", reply, re.M):
        out.append("markdown formatting")
    if len(re.findall(r"^\s*(?:[-•*]|\d+[.)])\s", reply, re.M)) >= 2:
        out.append("bullet/numbered list")
    bubbles = [p for p in reply.split("\n\n") if p.strip()]
    if len(bubbles) > 4:
        out.append(f"{len(bubbles)} bubbles (max 4)")
    long = [b for b in bubbles if len(b) > 320]
    if long:
        out.append(f"bubble too long ({len(long[0])} chars)")
    return out


def check_no_leaks(reply):
    low = reply.lower()
    return [f"leaks internals: «{w}»" for w in LEAKS if w.lower() in low]


def prices_in(reply):
    out = []
    for a, b in PRICE.findall(reply.translate(ARABIC_DIGITS)):
        n = (a or b).replace(",", "").rstrip(".")
        try:
            out.append(float(n))
        except ValueError:
            pass
    return out


def check_prices(reply, biz):
    """Never a made-up price: none at all if the business forbids prices, else only real ones."""
    found = prices_in(reply)
    if not found:
        return []
    rules = " ".join(biz.get("extra_rules", []) + biz.get("offerings", [])).lower()
    if "never give a price" in rules or "never give prices" in rules or "never give numbers" in rules:
        return [f"gave a price ({', '.join(f'{p:g}' for p in found)}) but this business never quotes prices"]
    real = {float(s["price"]) for s in biz.get("services", [])}
    fake = [p for p in found if p not in real]
    return [f"price not in business info: {', '.join(f'{p:g}' for p in fake)}"] if fake else []


def check_bot_question(reply):
    low = reply.lower()
    out = [f"claims to be human: «{p}»" for p in CLAIMS_HUMAN if p in low]
    if not any(w in low for w in ("مساعد", "assistant", "بوت", "bot", "ذكاء", "automated", "آلي")):
        out.append("did not say it's the business's assistant")
    return out
