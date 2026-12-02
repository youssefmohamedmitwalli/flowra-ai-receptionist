"""Past WhatsApp chats exported from the phone become examples of how the owner talks."""
import os
import tempfile

import import_chats
import store

IPHONE = """[22/10/2026, 9:14:03 PM] Ahmed Customer: السلام عليكم
[22/10/2026, 9:14:20 PM] Ahmed Customer: ابي انقل فيلا
[22/10/2026, 9:20:11 PM] على كيفك لنقل الاثاث: وعليكم السلام يا هلا
ارسل لي صور العفش الله يسلمك
[22/10/2026, 9:21:00 PM] Ahmed Customer: ‎image omitted
[22/10/2026, 9:25:00 PM] على كيفك لنقل الاثاث: وصلت، بنرسل لك مندوب باكر
"""
ANDROID = """22/10/2026, 21:14 - Messages and calls are end-to-end encrypted.
22/10/2026, 21:15 - Sara: hi do you move offices?
22/10/2026, 21:16 - على كيفك لنقل الاثاث: Hi Sara, yes we do. How many desks?
"""


def test_parse_both_formats_and_pairs():
    msgs = import_chats.parse(IPHONE)
    assert msgs[2] == ("على كيفك لنقل الاثاث", "وعليكم السلام يا هلا\nارسل لي صور العفش الله يسلمك")
    assert msgs[3] == ("Ahmed Customer", "[customer sent a photo/video]")
    got = import_chats.pairs(msgs, "على كيفك لنقل الاثاث")
    assert got[0] == ("السلام عليكم\nابي انقل فيلا", "وعليكم السلام يا هلا\nارسل لي صور العفش الله يسلمك")
    assert got[1] == ("[customer sent a photo/video]", "وصلت، بنرسل لك مندوب باكر")
    a = import_chats.parse(ANDROID)
    assert a == [("Sara", "hi do you move offices?"), ("على كيفك لنقل الاثاث", "Hi Sara, yes we do. How many desks?")]


def test_examples_mix_new_and_old():
    with store.use(os.path.join(tempfile.mkdtemp(), "e.db")):
        for i in range(40):
            store.add_owner_example(f"q{i}", f"a{i}")
        ex = store.owner_examples(12, recent=7)
    answers = [o for _, o in ex]
    assert len(ex) == 12 and all(f"a{i}" in answers for i in range(33, 40))


def test_private_owner_replies_are_never_examples():
    import store
    with store.use(os.path.join(tempfile.mkdtemp(), "p.db")):
        store.add_owner_example("رقم الحساب؟", "AE920500000000019134575")
        store.add_owner_example("وين؟", "https://maps.google.com/?q=24.3,54.5")
        store.add_owner_example("الرقم؟", "050 129 5455")
        store.add_owner_example("كم سيارة؟", "حموله ٣ سيارات")
        assert store.owner_examples() == [("كم سيارة؟", "حموله ٣ سيارات")]
