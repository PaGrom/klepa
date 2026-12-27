"""#1034: after somebody was given things of their own, Core keeps for them alone what the model remembers, for it may
come from there. Not when the fact says no more than the words they typed or spoke just now: nothing in it came from
elsewhere."""

from __future__ import annotations

import json

import pytest

from klepa_core.host.tools import ToolRefused
from klepa_core.knowledge import Said
from klepa_core.still_says import says_more
from test_memory_tools import MEMBER, OWNER, call, mem, module_said, spaces, turn  # noqa: F401  (mem is a fixture)
from test_tools import read_as, store

NAMES = ("Nora", "Felix")
TYRES = {
    "statement": "The winter tyres are on the balcony.", "quote": "the winter tyres are on the balcony",
    "about": "Winter tyres", "field": "other", "what": "storage location", "value": "on the balcony",
}  # fmt: skip


def more(statement, quote, about=None, kind=None, value=None, repeat=None, speaker="Nora"):
    return says_more(Said(statement, quote, kind, value, repeat), about, speaker, NAMES)


@pytest.mark.parametrize(
    ("statement", "quote", "about"),
    [
        ("The winter tyres are on the balcony.", "the winter tyres are on the balcony", "Winter tyres"),
        ("Your bike is in the cellar.", "my bike is in the cellar", "Your bike"),
        ("Nora's bike is in the cellar", "my bike is in the cellar", "Nora's bike"),
        ("You left the spare keys with the neighbours.", "I left the spare keys with the neighbours", "Spare keys"),
        ("You\u2019re the one with the keys", "I'm the one with the keys", None),
        ("The plumber only comes on Tuesdays", "the plumber only comes on Tuesdays", "The plumber"),
        ("Room 7 is on the 14th", "room 07 is on the 14", None),
        ("The boiler was serviced on 4 January 2027", "the boiler was serviced on 04.01.2027", "Boiler"),
        ("Tyres: the balcony", "the tyres are on the balcony", None),  # less than was said
        ("Your bike is in the cellar", "please remember, my bike is in the cellar", None),
        ("Felix's bike is in the cellar", "remember, Felix's bike is in the cellar", "Felix"),
        ("Felix's shoe size is 43", "Felix's shoe size is 43, keep that in mind", "Felix"),
        ("Felix's birthday: 5 May", "Felix's birthday is on 5 May", "Felix"),
        ("Felix: \u201cthe balcony\u201d \u2014 tyres", "Felix, the tyres are on the balcony", None),
    ],
)
def test_words_of_their_own_say_no_more(statement, quote, about):
    assert not more(statement, quote, about)


@pytest.mark.parametrize(
    ("statement", "quote", "about"),
    [
        ("The operation is on the 14th", "it is on the 14th", None),
        ("It is on the 14th", "it is on the 14th", "The clinic"),  # what it is about tells it too
        ("Cancer: the clinic", "cancel the clinic", None),  # a like word is another word
        ("The clinic is on the 14th of May", "the clinic is on the 14th", None),
        ("The boiler was serviced on 4 March 2027", "the boiler was serviced on 04.01.2027", None),
        ("The visit is in January, room 4", "the visit is in room 4", None),
        ("The visit is at 15", "the visit is at 5", None),
        ("The bike is in the cellar, not the garage", "the bike is in the cellar", None),
        ("Felix has the keys", "he has the keys", None),
        ("Your keys are at home", "the keys are at home", None),  # whose they are, nobody said
        ("Nora's keys are at home", "the keys are at home", None),
        ("Felix left the keys", "I left the keys", None),  # not the speaker
        ("You have the keys", "the keys", None),
        ("Felix is ill, the clinic on 7 March", "Felix is not ill, the clinic called on 7 March", None),
        ("Felix is ill", "Felix isn't ill", None),
        ("Nora is not ill, Felix is ill", "Nora is not ill, Felix is not ill", None),  # one of two is lost
        ("Nora has an operation on the 14th", "my mother has an operation on the 14th", None),  # somebody else's
        ("You are ill", "my sister is ill, are you there", None),
        ("You are ill", "my Felix is ill", None),
        ("Your operation is on the 14th", "my family has the operation on the 14th", None),
        ("Nora has an operation on the 14th", "I know she has an operation on the 14th", None),  # who "she" is
        ("Felix has an operation on the 14th", "Felix's mother has an operation on the 14th", None),
        ("Is ill", "Felix's teacher is ill", "Felix"),
        ("Felix is ill", "I know Felix's teacher is ill", None),
        ("The results are bad", "the results arent bad", None),
        ("You \U0001f930 on the 14th", "I am there on the 14th", None),  # a sign may tell it as well
        ("Felix is HIV+", "Felix is HIV", None),
    ],
)
def test_any_word_more_is_more(statement, quote, about):
    assert more(statement, quote, about)


@pytest.mark.parametrize(
    ("value", "quote", "found"),
    [
        ("2027-05-14", "the clinic, the 14th, 2027", True),  # the month came from elsewhere
        ("2027-05-14", "the clinic, room 5, on the 14th, 2027", True),  # and so did it here
        ("2027-05-14", "the clinic, 2027-05-14", False),
        ("2027-05-14", "in May, the clinic on the 14th, 2027", True),  # not beside its day: in doubt
        ("2027-01-14", "Jan called: the clinic, the 14th, 2027", True),  # a name
        ("2027-05-14", "the clinic, 14 May 2027", False),
        ("2027-05-14", "the clinic, 14.05.2027", False),
        ("2027-05-05", "the clinic, the 5th, 2027", True),  # one 5 is not a day and a month
        ("2027-05-05", "the clinic, 05.05.2027", False),
        ("--05-14", "the clinic, 14 May", False),
        ("---14", "the clinic, the 14th", False),
    ],
)
def test_a_month_must_have_been_said(value, quote, found):
    assert more("The clinic", quote, kind="date", value=value) is found


def test_what_the_value_says_counts_too():
    """`recall` and `search` find a fact by its value, and `_backs` looks only at the numbers of one that has any."""
    assert more("The dose is 400", "the dose is 400", kind="number", value="400 mg sertraline")
    assert more("The dose is 400", "the dose is 400", kind="date", value="400 mg sertraline")  # no date at all
    assert not more("The dose is 400", "the dose is 400", kind="number", value="400")
    assert not more("The dose is 400 mg", "the dose is 400 mg", kind="number", value="400 mg")


def test_a_repeat_must_have_been_said():
    assert more("300 on 5 March 2027", "300 on 5 March 2027", kind="date", value="2027-03-05", repeat="monthly")
    assert not more("300 on 5 March 2027", "300 on 5 March 2027", kind="date", value="2027-03-05")
    assert not more("300 on 5 March", "300 on 5 March", kind="date", value="--03-05", repeat="yearly")  # every one has


# ---- through the tool ------------------------------------------------------------------------------------------------
@pytest.fixture
def shown(mem, tmp_path):  # noqa: F811
    """Nora's own mailbox was read in this session."""
    mem[0].names.update({"owner": "Nora", "member": "Felix"})
    module_said(mem, tmp_path, "read")
    return mem


def remember(stand, fact, words=None, *, run="run-1", message=10, **more):
    turn(stand, OWNER, run, words or fact["quote"], message, **more)
    return call(stand, "remember", fact, run_id=run)


def test_what_they_said_themselves_is_the_familys_after_something_of_their_own(shown):
    done = remember(shown, TYRES, "Remember: the winter tyres are on the balcony")
    assert done["space"] == "shared"
    assert "say" not in done  # as on every other day


RING = {"statement": "Nora is giving Felix a ring", "quote": "I am giving Felix a ring"}


@pytest.fixture(params=["an ordinary day", "after something of their own"])
def any_day(request, mem, tmp_path):  # noqa: F811
    mem[0].names.update({"owner": "Nora", "member": "Felix"})
    if request.param != "an ordinary day":
        module_said(mem, tmp_path, "read")
    return mem


def test_a_present_is_kept_though_the_model_does_not_call_it_private(any_day):
    """What the family has been told cannot be taken back; a word more from the person can share it."""
    done = remember(any_day, RING, "Remember: I am giving Felix a ring for his birthday")
    assert done["space"] == "personal"
    assert "as it tells of a present" in done["say"]
    assert "theirs alone" in done["say"]
    assert "for_everyone" in done["say"]
    kept = any_day[0].conn.execute("SELECT by_core FROM fact").fetchall()
    assert [row[0] for row in kept] == [0]  # a secret, as if they had asked
    logged = any_day[0].conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'memory_present'").fetchone()[0]
    assert logged == 1
    remember(any_day, RING, "Remember: I am giving Felix a ring for his birthday", run="run-2", message=11)
    logged = any_day[0].conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'memory_present'").fetchone()[0]
    assert logged == 1  # the same once more is nothing new


@pytest.mark.parametrize(
    "words",
    ["Remember: the ring is in the cellar. It is a present for Felix",
     "The ring is in the cellar, it's a present for Felix",
     "I am giving Felix a ring. Remember: the ring is in the cellar",
     "The ring is in the cellar. It is a present for my husband",
     "I have a present for Felix, a ring. The ring is in the cellar",
     "I have a present for Felix: a ring. The ring is in the cellar"],
)  # fmt: skip
def test_what_else_is_said_of_a_present_is_kept_too(any_day, words):
    fact = {"statement": "The ring is in the cellar", "quote": "ring is in the cellar"}
    assert remember(any_day, fact, words)["space"] == "personal"


PARTY = "Felix's birthday party is on 5 March in the garden"


@pytest.mark.parametrize(
    ("statement", "words"),
    [("The guests come on 5 March", "The guests come on 5 March: I am giving a ring to Felix"),
     ("The guests come on 5 March", "The guests come on 5 March, I am giving Felix a ring this year"),
     ("Felix has his birthday on 5 March", "Felix has his birthday on 5 March. I am giving Felix a birthday ring"),
     ("Felix wears size 43", "Felix wears size 43. I am giving Felix a ring"),
     (PARTY, PARTY + ". Remind me to buy him a present"), (PARTY, PARTY + ", we need a present for him"),
     (PARTY, PARTY + ". It is a present for Otto that I need"),
     ("The plumber is here on Tuesday", "The plumber is here on Tuesday. The present for Felix is in the wardrobe"),
     ("My car is at the garage", "My car is at the garage. My present for Felix is in the wardrobe"),
     ("My husband has a doctor's visit on Tuesday",
      "My husband has a doctor's visit on Tuesday. The present for my husband is in the wardrobe"),
     ("My son wears size 34", "My son wears size 34. I want to give my son a bike"),
     ("The plumber comes on Tuesday", "The plumber comes on Tuesday. I hid a present for Felix"),
     ("The plumber comes on Tuesday", "I have a present for Felix, the plumber comes on Tuesday")],
)  # fmt: skip
def test_what_is_no_part_of_the_present_is_the_familys(any_day, statement, words):
    assert remember(any_day, {"statement": statement, "quote": statement}, words)["space"] == "shared"


def test_a_birthday_is_no_secret_though_the_model_quotes_the_whole_sentence(mem):  # noqa: F811
    mem[0].names.update({"owner": "Nora", "member": "Felix"})
    words = PARTY + ", we need a present for him"
    assert remember(mem, {"statement": PARTY, "quote": words}, words)["space"] == "shared"


@pytest.mark.parametrize(
    "said",
    [
        "I bought Felix shoes, size 43",
        "A gift voucher from the shop lies in the drawer",
        "We gave Felix a ring last year",
    ],
)
def test_no_present_is_the_familys(any_day, said):
    told = said.replace("I bought", "You bought")
    assert remember(any_day, {"statement": told, "quote": said}, said)["space"] == "shared"


def test_a_present_for_everyone_by_their_word(any_day):
    remember(any_day, RING, "I am giving Felix a ring")
    words = "I am giving Felix a ring, that is for everyone"
    assert remember(any_day, RING | {"for_everyone": True}, words, run="run-2", message=11)["space"] == "shared"


def test_a_word_more_is_theirs_alone_as_before(shown):
    fact = {"statement": "Nora has an operation on the 14th", "quote": "it is on the 14th"}
    done = remember(shown, fact, "Remember that for me, it is on the 14th")
    assert done["space"] == "personal"
    assert "as they were given things of their own before" in done["say"]
    kinds = {row[0] for row in shown[0].conn.execute("SELECT kind FROM event_log")}
    assert "memory_caution" in kinds
    assert "memory_present" not in kinds
    assert "theirs alone" in done["say"]


def test_the_name_of_the_field_is_shown_to_nobody(shown):
    """So it is not compared: the model gives nearly every fact one of its own ("storage location")."""
    remember(shown, TYRES | {"what": "alimony"})
    turn(shown, MEMBER, "run-2", "where are the tyres?", 20)
    for tool, params in (("recall", {"about": "tyres"}), ("recall", {}), ("search", {"query": "tyres"})):
        found = json.dumps(call(shown, tool, params, run_id="run-2"))
        assert "balcony" in found
        assert "alimony" not in found


@pytest.mark.parametrize(
    "words",
    [
        "the winter tyres are on the balcony, only for me",
        "for everyone - no, just me: the winter tyres are on the balcony",
        "it is a secret: the winter tyres are on the balcony",
        "Don't tell Felix: the winter tyres are on the balcony",
        "Don\u2019t tell Felix: the winter tyres are on the balcony",
        "the winter tyres are on the balcony, keep it to yourself",
        "the winter tyres are on the balcony, dont show Felix",
        "between you and me, the winter tyres are on the balcony",
    ],
)
def test_a_word_that_it_is_a_secret_keeps_the_caution(shown, words):
    """The model should have said `private`; where it forgets that, the caution still holds."""
    assert remember(shown, TYRES, words)["space"] == "personal"


@pytest.mark.parametrize(
    ("words", "quote", "statement"),
    [
        ("he is still at the clinic", "ill at the clinic", "Ill at the clinic"),
        ("the school was unhappy with Felix", "happy with Felix", "Happy with Felix"),
        ("Felix is illegally parked", "Felix is ill", "Felix is ill"),
        ("It is not true that Felix is ill. Remember that", "Felix is ill", "Felix is ill"),
        ("Felix sold the car? No, he has it", "Felix sold the car", "Felix sold the car"),
        ("Felix must not know about the ring in the drawer",) * 3,
        ("don't let Felix see the ring in the drawer",) * 3,
    ],
)
def test_a_quote_out_of_its_place_is_not_what_they_said(shown, words, quote, statement):
    assert remember(shown, {"statement": statement, "quote": quote}, words)["space"] == "personal"


@pytest.mark.parametrize(
    "words",
    [
        "Is my operation on the 14th?",
        "my operation on the 14th, right?",
        "my operation on the 14th. Right?",
        "Remember: my operation on the 14th is at 9.30, isn't it?",
    ],
)
def test_a_question_says_nothing_itself(shown, words):
    """That it is so, Klepa told them, and may have it from a letter."""
    fact = {"statement": "Your operation on the 14th", "quote": "my operation on the 14th"}
    assert remember(shown, fact, words)["space"] == "personal"


def test_a_question_that_is_the_whole_quote_says_nothing_either(shown):
    fact = {"statement": "Your operation is on the 14th", "quote": "is my operation on the 14th?"}
    assert remember(shown, fact, "is my operation on the 14th? I forgot")["space"] == "personal"


def test_a_question_of_its_own_beside_it_is_none_about_it(shown):
    words = "What is on today? And remember: the winter tyres are on the balcony. The old ones are sold. Any news?"
    assert remember(shown, TYRES, words)["space"] == "shared"


def test_do_not_forget_is_no_no(shown):
    assert remember(shown, TYRES, "Don't forget: the winter tyres are on the balcony")["space"] == "shared"


def test_what_tells_a_secret_of_theirs_stays_theirs(shown):
    ring = {"statement": "Nora ordered a ring for Felix", "quote": "I ordered a ring for Felix", "private": True}
    assert remember(shown, ring, "Only for me: I ordered a ring for Felix")["space"] == "personal"
    again = {"statement": "The ring for Felix is in the drawer", "quote": "the ring for Felix is in the drawer"}
    assert remember(shown, again, run="run-2", message=11)["space"] == "personal"
    assert remember(shown, TYRES, run="run-3", message=12)["space"] == "shared"


def own(stand, number, statement, quote, words, **more):
    return remember(stand, {"statement": statement, "quote": quote} | more, words, run=f"run-{number}", message=number)


def test_what_the_caution_kept_is_no_secret(shown):
    """Else each fact it keeps would hold back the next one with a word of it, and that one the next."""
    assert (
        own(shown, 20, "The boiler in the flat was serviced", "it was serviced", "it was serviced")["space"]
        == "personal"
    )
    assert own(shown, 21, "The boiler is in the cellar", "the boiler is in the cellar", "the boiler is in the cellar")[
        "space"] == "shared"  # fmt: skip


def test_what_the_caution_kept_becomes_a_secret_once_they_ask(shown):
    own(shown, 20, "The boiler in the flat was serviced", "it was serviced", "it was serviced")
    asked = own(
        shown,
        21,
        "The boiler in the flat was serviced",
        "it was serviced",
        "only for me: it was serviced",
        private=True,
    )
    assert (asked["status"], asked["space"]) == ("same", "personal")
    assert own(shown, 22, "The boiler is loud", "the boiler is loud", "the boiler is loud")["space"] == "personal"


def test_what_a_paper_of_theirs_says_is_no_secret_until_they_ask(shown):
    """Else one private folder would hold back nearly every sentence."""
    conn = shown[0].conn
    store(conn, "ev-own", "owner", "own.pdf", private=True)
    read_as(conn, "ev-own", "The boiler was serviced. The car was sold.")

    def from_it(number, said, **more):
        turn(shown, OWNER, f"run-{number}", "keep that", number)
        fact = {"statement": said, "quote": said, "record": "ev-own", "page": 1} | more
        assert call(shown, "remember", fact, run_id=f"run-{number}")["space"] == "personal"

    from_it(20, "The boiler was serviced")
    from_it(21, "The car was sold")
    assert own(shown, 22, "The boiler is loud", "the boiler is loud", "the boiler is loud")["space"] == "shared"
    from_it(23, "The boiler was serviced", private=True)
    assert own(shown, 24, "The boiler is old", "the boiler is old", "the boiler is old")["space"] == "personal"
    assert own(shown, 25, "The car is red", "the car is red", "the car is red")["space"] == "shared"


def test_a_secret_stays_one_when_the_caution_keeps_its_new_value(shown):
    code = {"about": "Locker", "field": "id", "what": "code"}
    own(shown, 20, "The locker code is 4471", "the locker code is 4471", "only for me: the locker code is 4471",
        private=True, value="4471", **code)  # fmt: skip
    new = own(shown, 21, "The locker code is 5582", "it is 5582 now", "it is 5582 now", value="5582", **code)
    assert (new["status"], new["space"]) == ("updated", "personal")
    assert own(shown, 22, "The locker is green", "the locker is green", "the locker is green")["space"] == "personal"


@pytest.mark.parametrize(
    ("statement", "quote"),
    [("The box is in the drawer", "the box with the ring is in the drawer"),
     ("The drawer sticks, the ring is stuck", "the drawer sticks, the ring is stuck")],
)  # fmt: skip
def test_a_secret_is_looked_for_in_the_quote_too(shown, statement, quote):
    own(shown, 20, "A ring for Felix", "a ring for Felix", "only for me: a ring for Felix", private=True)
    assert own(shown, 21, statement, quote, quote)["space"] == "personal"


def test_a_secret_they_forgot_or_changed_holds_nothing_back(shown):
    drink = {"about": "Nora", "field": "other", "what": "drink"}
    own(shown, 20, "Nora drinks tea", "I drink tea", "only for me: I drink tea", private=True, value="tea", **drink)
    own(
        shown,
        21,
        "Nora drinks cocoa",
        "I drink cocoa",
        "only for me: I drink cocoa",
        private=True,
        value="cocoa",
        **drink,
    )
    assert own(shown, 22, "The tea is on the shelf", "the tea is on the shelf", "the tea is on the shelf")[
        "space"] == "shared"  # fmt: skip
    done = own(shown, 23, "The ring is gold", "the ring is gold", "only for me: the ring is gold", private=True)
    turn(shown, OWNER, "run-24", "forget it", 24)
    call(shown, "forget", {"item": done["fact"]}, run_id="run-24")
    assert own(shown, 25, "The gold paint is empty", "the gold paint is empty", "the gold paint is empty")[
        "space"] == "shared"  # fmt: skip


def test_what_it_is_about_must_be_said_too(shown):
    about = {"statement": "It is on the 14th", "quote": "it is on the 14th", "about": "Operation"}
    assert remember(shown, about)["space"] == "personal"


def test_an_older_message_is_no_word_of_now(shown):
    remember(shown, TYRES | {"private": True}, "Only for me: the winter tyres are on the balcony")
    turn(shown, OWNER, "run-2", "where are my skis?", 11)
    skis = {"statement": "The skis are in the attic", "quote": "the skis are in the attic"}
    turn(shown, OWNER, "run-3", "the skis are in the attic", 12)
    turn(shown, OWNER, "run-4", "thanks", 13)
    assert call(shown, "remember", skis | {"message": 12}, run_id="run-4")["space"] == "personal"
    assert call(shown, "remember", TYRES | {"message": 10}, run_id="run-4")["space"] == "personal"


def test_a_forward_is_no_word_of_theirs(shown):
    turn(shown, OWNER, "run-1", "the winter tyres are on the balcony", 10, forwarded=True)
    with pytest.raises(ToolRefused):
        call(shown, "remember", TYRES)


def test_a_press_is_no_word_of_theirs(shown, monkeypatch):
    """The model wrote what stands on a button, and may have it from a letter."""
    plain = type(shown[0].messages).text
    monkeypatch.setattr(type(shown[0].messages), "text",
                        lambda self, *ids, strict=False: None if strict else plain(self, *ids))  # fmt: skip
    assert remember(shown, TYRES)["space"] == "personal"


def test_for_everyone_is_said_as_before(shown):
    done = remember(shown, TYRES | {"for_everyone": True}, "For everyone: the winter tyres are on the balcony")
    assert done["say"] == "kept for the whole family, as they asked: say so in the line"


def test_private_stays_private(shown):
    assert remember(shown, TYRES | {"private": True})["space"] == "personal"
    assert spaces(shown) == ["personal:owner"]


def test_the_log_says_whether_the_caution_kept_it(shown):
    remember(shown, TYRES)
    remember(shown, {"statement": "The skis are waxed", "quote": "the skis"}, run="run-2", message=11)
    remember(shown, TYRES | {"private": True}, run="run-3", message=12)  # not the caution's
    rows = shown[0].conn.execute("SELECT data FROM event_log WHERE kind = 'memory_caution' ORDER BY id").fetchall()
    assert [json.loads(row[0])["kept"] for row in rows] == [False, True]
    assert "tyres" not in str([row[0] for row in rows])


def test_what_the_caution_keeps_twice_is_no_wish_of_theirs(shown):
    """#1090: only who asks has the second message written down with the fact."""
    for message in (20, 21):
        own(shown, message, "The boiler in the flat was serviced", "it was serviced", "it was serviced")
    rows = shown[0].conn.execute("SELECT version, by_core FROM fact").fetchall()
    assert [tuple(row) for row in rows] == [(1, 1)]
