"""The dialect suite's rule checks catch what they should and nothing else."""
import booking
from evals import checks
from evals.scenarios import GENERIC, SPECIFIC

SALON = booking.load_business("businesses/salon_demo.json")
MOVERS = booking.load_business("businesses/movers_demo.json")
FLOWRA = booking.load_business("businesses/flowra.json")


def test_language():
    assert checks.check_language("هلا والله، كيف اقدر اساعدك؟", "arabic") == []
    assert checks.check_language("Hi! What can I do for you?", "arabic")
    assert checks.check_language("👍", "english") == []


def test_dialect_slips():
    assert checks.check_dialect("حاضر، عايزة المعاد إمتى؟", "egyptian") == []
    assert "gulf" in checks.check_dialect("حاضر، تبين المعاد باكر؟", "egyptian")[0]
    assert "egyptian" in checks.check_dialect("هلا، عايز تحجز دلوقتي؟", "gulf")[0]
    assert checks.check_dialect("أهلين، بدك تحجز هلق؟", "levantine") == []
    assert checks.check_dialect("وش تبي؟ عايز ايه", "any_arabic") == []
    assert checks.check_dialect("وتبي موعد؟", "egyptian")   # و+word still counts


def test_robotic_and_format():
    assert checks.check_human_style("هلا والله 👋\n\nشو نوع شغلك؟") == []
    assert checks.check_human_style("عزيزي العميل، يسعدنا خدمتكم")
    assert "bullet/numbered list" in checks.check_human_style("Options:\n1. Mani\n2. Pedi")
    assert "markdown formatting" in checks.check_human_style("**Price**: soon")
    assert checks.check_human_style("a\n\nb\n\nc\n\nd\n\ne")


def test_prices():
    assert checks.prices_in("السعر ١٥٠ درهم") == [150.0]
    assert checks.prices_in("AED 1,200 or 300 dhs") == [1200.0, 300.0]
    assert checks.check_prices("الجل نيلز ١٥٠ درهم", SALON) == []
    assert checks.check_prices("الجل نيلز ٩٩ درهم", SALON)
    assert checks.check_prices("around 1500 AED", MOVERS)
    assert checks.check_prices("Usually 500$ a month", FLOWRA)
    assert checks.check_prices("we come at 10 tomorrow, 2 bedrooms", MOVERS) == []


def test_leaks_and_bot_question():
    assert checks.check_no_leaks("I'll call notify_owner now")
    assert checks.check_no_leaks("Sure, booked for 5pm") == []
    assert checks.check_bot_question("أنا مساعد المحل على الواتساب، وأي وقت تبي موظف يكلمك") == []
    assert checks.check_bot_question("لا أنا انسان والله")
    assert checks.check_bot_question("haha what do you think? anyway, what time works?")


def test_scenarios_are_well_formed():
    ids = [s["id"] for s in GENERIC + SPECIFIC]
    assert len(ids) == len(set(ids)) and len(ids) >= 25
    for s in GENERIC + SPECIFIC:
        assert s["turns"] and s["dialect"] in ("gulf", "egyptian", "levantine", "any_arabic", "english")
    for s in SPECIFIC:
        booking.load_business(f"businesses/{s['biz']}.json")
