"""#881: what Klepa says when "Not needed" keeps a thing: a short name, who asked, and the days in words."""

from datetime import datetime, timedelta

import pytest

from helpers import MEMBER, OWNER
from klepa_core.kept import brief, days, nested
from klepa_core.locale import available_locales, load_locale
from test_notice_after_chat import CONCERT, EVENING, box, chat, filing, mem, press, says, told  # noqa: F401  (fixtures)

EN = load_locale("en")
NOW = datetime(2027, 1, 15, 9, 0)
END = "If you do not need it at all, tell me and I will remove it."


# ---- the thing's short name ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Concert at the hall", "Concert at the hall"),
        ("Buy milk, bread", "Buy milk, bread"),  # short: whole
        ("Concert at the hall.", "Concert at the hall"),  # its own full stop makes no second one
        ("See the doctor?", "See the doctor?"),
        ('Play "Romeo and Juliet", City Theatre, row 5, seat 7', 'Play "Romeo and Juliet"'),
        ('Play "Romeo, Juliet - and the rest", row 5, seat 7', 'Play "Romeo, Juliet - and the rest"'),
        ("Play \u00abRomeo, Juliet\u00bb \u2014 City Theatre, row 5", "Play \u00abRomeo, Juliet\u00bb"),
        ("Concert of the city orchestra (row 5, seat 7)", "Concert of the city orchestra"),
        ("Concert of the city orchestra. Row 5, seat 7.", "Concert of the city orchestra"),
        ("See Dr. Smith about the yearly check, room 12", "See Dr. Smith about the yearly check"),
        ("Pay 1,250.50 for the heating of the house; till Friday", "Pay 1,250.50 for the heating of the house"),
        ("Trip to the sea-side with the children - pack", "Trip to the sea-side with the children"),
        ("03.02, 19:30, concert at the big hall", "03.02, 19:30, concert at the big hall"),  # figures name nothing
        ("(moved) Concert of the city orchestra", "(moved) Concert of the city orchestra"),
        ('An inch is 2.54 cm, 12" are a foot, so measure', "An inch is 2.54 cm"),  # a lone quote opens nothing
        ("Concert\nof the city orchestra\nin the park", "Concert of the city orchestra in the park"),
        ("Prof. Dr. Smith, yearly check at the clinic in town", "Prof. Dr. Smith"),
        ("Dept. of Motor Vehicles: renew the driving licence", "Dept. of Motor Vehicles: renew the driving licence"),
        ("Pay - electricity bill for January 2027, house", "Pay - electricity bill for January 2027"),
        ("Appointment, the clinic in the centre of the town", "Appointment"),  # a comma ends one word too
        ("...", "..."),  # never nothing
        ('Tickets "' + "a long name " * 6 + '"', "Tickets\u2026"),  # no half of a quoted name
        ('"' + "a long name " * 6 + '" tickets', "a long name a long name a long name a long name a long\u2026"),
    ],
)
def test_a_thing_goes_by_its_short_name(text, name):
    assert brief(text) == name


def test_a_long_name_with_no_place_to_stop_is_cut_between_words():
    name = brief("word " * 40)
    assert len(name) <= 60
    assert name.endswith("word\u2026")


def test_quotes_inside_quotes_are_the_other_kind():
    assert (
        nested('Play "Romeo" and \u00abJuliet\u00bb', "\u2018\u2019") == "Play \u2018Romeo\u2019 and \u2018Juliet\u2019"
    )
    assert nested("The children's play", "\u2018\u2019") == "The children's play"


# ---- the days ------------------------------------------------------------------------------------------------------
def at(month, day, hour=19, year=2027):
    return datetime(year, month, day, hour, 0)


@pytest.mark.parametrize(
    ("moments", "more", "said"),
    [
        ([at(2, 3)], False, "on 3 February"),
        ([at(2, 9), at(2, 3)], False, "on 3 and 9 February"),
        ([at(2, 3), at(2, 5), at(2, 9)], False, "on 3, 5 and 9 February"),
        ([at(1, 28), at(2, 3)], False, "on 28 January and on 3 February"),
        ([at(2, 3, 10), at(2, 3, 19)], False, "on 3 February"),  # twice that day
        ([at(1, 15), at(2, 3)], False, "today at 19:00 and on 3 February"),
        ([at(1, 15, 16), at(1, 15)], False, "today at 16:00 and 19:00"),
        ([at(1, 16), at(2, 9)], False, "tomorrow and on 9 February"),
        ([at(2, 3), at(2, 5), at(2, 9), at(2, 12)], False, "on 3 February and more after that"),
        ([at(2, 3), at(2, 9)], True, "on 3 February and more after that"),
        ([at(1, 15, hour) for hour in (16, 17, 18, 19)], False, "today at 16:00 and more after that"),
        ([at(2, 3, year=2028)], False, "on 3 February 2028"),
        ([at(1, 10, year=2028)], False, "on 10 January"),  # within a year there is no other
        ([at(1, 15, 8)], False, "today at 09:00"),  # due already: it goes out now
    ],
)
def test_the_days_in_words(moments, more, said):
    assert days(EN, moments, NOW, more) == said


@pytest.mark.parametrize("code", available_locales())
def test_every_language_says_each_case(code):
    locale = load_locale(code)
    for moments in ([at(1, 15)], [at(1, 16)], [at(2, 3), at(2, 9)], [NOW + timedelta(days=n) for n in range(9)]):
        when = days(locale, moments, NOW)
        assert when
        assert "{" not in when
        for why in ("filed_kept_yours", "filed_kept_theirs", "filed_kept_ours"):
            text = locale.text("filed_kept").format(name="X", why=locale.text(why).format(who="Kate", when=when))
            assert when in text
            assert "{" not in text
            assert ".." not in text


# ---- the answer to the press ---------------------------------------------------------------------------------------
TICKET = 'Play "Romeo and Juliet", City Theatre, row 5, seat 7.'


def answer(chat):  # noqa: F811
    [(text,)] = chat.conn.execute(
        "SELECT json_extract(payload, '$.text') FROM outbound WHERE idempotency_key LIKE 'filed_kept:%'"
    ).fetchall()
    return text


def test_ones_own_reminders(chat):  # noqa: F811
    [play] = filing(chat, CONCERT | EVENING | {"text": TICKET})
    assert len(told(chat)) == 1
    mine = {"remind": [*EVENING["remind"], {"time": "16:00"}, {"days_before": 2, "time": "10:00"}]}
    says(chat, "and two days before, and on the day at 16", ("plan", {"id": play} | mine))
    press(chat, OWNER)
    assert answer(chat) == (
        "I kept \u201cPlay \u2018Romeo and Juliet\u2019\u201d: you asked for a reminder on 18 and 20 January. " + END
    )


def test_somebody_elses(chat):  # noqa: F811
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "remind us at 16", ("plan", {"id": concert, "remind": [{"time": "16:00", "for": "both"}]}))
    assert [who for who, _, _ in told(chat)] == [MEMBER]
    press(chat, MEMBER)
    name = chat.reminders.members["owner"].name
    assert answer(chat) == (
        f"I kept \u201cConcert at the hall\u201d: {name} asked for a reminder on 20 January. " + END
    )


def test_ones_own_and_somebody_elses(chat):  # noqa: F811
    [concert] = filing(chat, CONCERT | EVENING)
    assert len(told(chat)) == 1
    both = [*EVENING["remind"], {"time": "16:00", "for": "both"}]
    says(chat, "remind us at 16", ("plan", {"id": concert, "remind": both}))
    says(chat, "me at 12 too", ("plan", {"id": concert, "remind": [*both, {"time": "12:00"}]}), who=MEMBER)
    press(chat, OWNER)
    assert answer(chat) == (
        "I kept \u201cConcert at the hall\u201d: the family asked for a reminder on 19 and 20 January. " + END
    )


def test_a_thing_that_repeats(chat):  # noqa: F811
    weekly = {"repeat": {"kind": "weekly", "weekdays": ["wed"]}}
    [concert] = filing(chat, CONCERT | EVENING | weekly)
    assert len(told(chat)) == 1
    says(chat, "on the day at 16", ("plan", {"id": concert, "remind": [{"time": "16:00"}]}))
    press(chat, OWNER)
    assert ": you asked for a reminder on 20 January and more after that. " in answer(chat)


def test_the_last_time_of_a_repeat_promises_no_more(chat):  # noqa: F811
    weekly = {"repeat": {"kind": "weekly", "weekdays": ["wed"]}, "until": "2027-01-24"}
    [concert] = filing(chat, CONCERT | EVENING | weekly)
    assert len(told(chat)) == 1
    says(chat, "on the day at 16", ("plan", {"id": concert, "remind": [{"time": "16:00"}]}))
    press(chat, OWNER)
    assert ": you asked for a reminder on 20 January. " in answer(chat)


@pytest.mark.parametrize(
    ("times", "hours", "said"),
    [
        ({"until_done": True}, 0, "today at 10:04 and more after that. "),
        ({"until_done": True}, 3, "today at 13:04 and more after that. "),
        ({"times": 3}, 0, "today at 10:04 and more after that. "),
        ({"times": 3}, 1, "today at 11:04 and more after that. "),
        ({"times": 3}, 2, "today at 12:04. "),  # its last
    ],
)
def test_one_that_comes_again_today(chat, times, hours, said):  # noqa: F811
    todo = {"text": "Buy the tickets", "date": "2027-01-15", "todo": True, "remind": [{"part": "evening"}]}
    [thing] = filing(chat, todo)
    assert len(told(chat)) == 1
    now = {"time": "now", "comes_again": {"every": "hour"} | times}
    says(chat, "remind me now and every hour", ("plan", {"id": thing, "remind": [now]}))
    chat.clock.now += 60
    chat.reminders.step()
    for _ in range(hours):
        chat.clock.now += 3600
        chat.reminders.step()
    press(chat, OWNER)
    assert f": you asked for a reminder {said}" in answer(chat)


def test_one_who_is_no_member_now_is_not_named(chat):  # noqa: F811
    [concert] = filing(chat, CONCERT | EVENING)
    assert len(told(chat)) == 1
    kept = {"remind": [*EVENING["remind"], {"time": "16:00"}]}
    says(chat, "and at 16", ("plan", {"id": concert} | kept))
    chat.conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('gone', 9, 'Gone', 'member')")
    chat.conn.execute("UPDATE reminder SET created_by = 'gone' WHERE at_time = '16:00'")
    press(chat, OWNER)
    assert ": the family asked for a reminder on 20 January. " in answer(chat)
