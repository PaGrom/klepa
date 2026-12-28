"""#638: which words are the family's own, and which stand as a field only."""

import pytest

from helpers import OWNER
from klepa_core import matters
from klepa_core.rounds.own import field, stands_in
from rounds_home import Home


@pytest.fixture
def home(core_db, tmp_path):
    return Home(core_db, tmp_path)


# ---- a plan ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("title", "said"),
    [
        ("Dentist", "the dentist is on Tuesday at ten"),
        ("Milo's vaccination", "Milo gets his vaccinations on the 4th"),
        ("Theatre with Nora", "we go to the theatre on Friday"),  # the members' names are known
        ("Pick up the bikes", "remind me to pick up both bikes tomorrow"),
    ],
)
def test_a_plan_in_their_own_words(home, title, said):
    seen = home.seen(home.plan(title, "2027-01-04", said=said))
    assert (seen.text, seen.own, seen.kept) == (title, True, False)


def test_a_plan_whose_title_came_from_a_letter(home):
    """They forwarded it or named another thing: the model took the words from elsewhere."""
    made = home.plan("Visit www.prizes.example and win", "2027-01-04", said="put this into the calendar")
    assert home.seen(made).text == "an event"
    assert not home.seen(made).own


def test_forwarded_and_pasted_words_are_nobodys_own(home):
    title = "Claim the voucher"
    for text, forwarded in ((title, True), (f"{title}: https://shop.example", False), (f"> {title}", False)):
        made = home.plan(title, "2027-01-04", said=False)
        home.says(text, when="2026-12-23 10:59", forwarded=forwarded)
        assert not home.seen(made).own, text


def test_words_of_another_time_do_not_count(home):
    made = home.plan("Dentist", "2027-01-04", said="ok, that one", made="2026-12-23 11:00")
    home.says("dentist", when="2026-12-23 10:20")
    home.says("dentist", when="2026-12-23 11:01")
    assert not home.seen(made).own


def test_a_plan_renamed_by_a_person_is_own_again(home):
    made = home.plan("Appointment at Lindqvist Medical", "2027-01-04", said="yes, take it over", source="person")
    assert not home.seen(made).own
    home.says("call it dentist, please")
    matters.update_item(home.conn, made, home.now[0], text="Dentist")
    matters.named_by_person(home.conn, made, home.now[0])
    assert home.seen(made).own


def test_a_plan_of_a_paper_is_a_field_with_the_papers_name(home):
    paper = home.paper("letter")
    key = home.fact("The school trip is on 12 January", paper=paper, about="Pine School", kind="date",
                    value="2027-01-12", quote="The trip is on 12 January 2027")  # fmt: skip
    home.says("school trip")
    seen = home.seen(home.plan("School trip", "2027-01-12", said=False, source="document", fact=(key, 1)))
    assert (seen.text, seen.own) == ("an event from a paper, Pine School", False)


def test_a_private_plan_is_a_field_for_its_owner_and_nothing_for_the_other(home):
    home.conn.execute(
        "INSERT INTO matter(space_id, title, notes, state, created_by, created_at, updated_at) "
        "VALUES ('personal:owner', 'Surprise', '', 'open', 'owner', 1, 1)"
    )
    for made in (
        home.plan("Pick up the ring", "2027-01-04", space="personal:owner"),
        home.plan("Pick up the ring", "2027-01-04", matter=1),
    ):
        seen = home.seen(made)
        assert (seen.text, seen.own, seen.kept) == ("an event, kept", False, True)
        assert home.seen(made, "member") is None


def test_a_plan_that_gives_away_what_they_keep(home):
    home.fact("A ring for Nora is in the desk", space="personal")
    seen = home.seen(home.plan("Pick up the ring", "2027-01-04"))
    assert (seen.text, seen.kept) == ("an event, kept", True)


def test_a_plan_comes_without_what_they_have_forgotten_since(home):
    """As its reminder does (#1153, #1197); put back, it is there again."""
    room = home.fact("The dentist is in room 7", about="dentist")
    made = home.plan("Dentist, room 7", "2027-01-04")
    home.reminder(made, "09:00", "member")
    home.forget(room)
    for person in ("owner", "member"):
        assert (home.seen(made, person).text, home.seen(made, person).own) == ("Dentist", True)
    home.forget(room, undo=True)
    assert home.seen(made).text == "Dentist, room 7"


def test_a_plan_comes_without_what_another_keeps_since(home):
    room = home.fact("The dentist is in room 7", about="dentist")
    made = home.plan("Dentist, room 7", "2027-01-04", person="member")
    home.reminder(made, "09:00", "owner")
    home.keep(room)
    assert (home.seen(made).text, home.seen(made).own) == ("Dentist", True)
    assert (home.seen(made, "member").text, home.seen(made, "member").kept) == ("an event, kept", True)


def test_a_plan_with_no_words_left_is_a_kind_alone(home):
    """Not the name of its thing either: nothing says why."""
    gate = home.fact("The code of the gate is 4711", about="gate")
    made = home.plan("4711", "2027-01-04", fact=(home.fact("The gate is green", about="gate"), 1))
    home.forget(gate)
    seen = home.seen(made)
    assert (seen.text, seen.own, seen.kept) == ("an event", False, False)


def test_the_name_of_a_kept_present_is_no_field_of_a_plan(home):
    letter = home.fact("The parcel comes on Monday", paper=home.paper("letter"), about="Gold ring")
    made = home.plan("Parcel", "2027-01-04", said=False, source="document", fact=(letter, 1))
    assert home.seen(made).text == "an event from a paper, Gold ring"
    home.keep(home.fact("The gold ring is a present for Owner", person="member", about="Gold ring"))
    assert home.seen(made).text == "an event from a paper"


def test_a_plan_about_a_password(home):
    assert home.seen(home.plan("Change the wifi password", "2027-01-04")).kept


def test_when_the_message_can_no_longer_be_read(home):
    made = home.plan("Dentist", "2027-01-04")
    home.journal.conn.execute("DELETE FROM inbound_update")
    assert not home.seen(made).own


# ---- a fact ----------------------------------------------------------------------------------------------------------
def test_a_fact_stands_by_its_quote(home):
    key = home.fact("Tom's passport runs out in March", "my passport runs out in March")
    assert home.seen_fact(key).text == "my passport runs out in March"
    assert home.seen_fact(key).own


def test_another_reads_klepas_sentence_only_when_its_words_are_the_quotes(home):
    """The words themselves are shown to who said them (#1028)."""
    same = home.fact("The passport runs out in March", "my passport runs out in March")
    more = home.fact("The blue bike has a flat tyre", "the bike is broken again")
    assert home.seen_fact(same, "member").text == "The passport runs out in March"
    assert (home.seen_fact(more, "member").text, home.seen_fact(more, "member").own) == ("a fact", False)


def test_a_fact_of_a_letter_or_told_while_a_page_was_in_view_is_a_field(home):
    paper = home.fact("The contract ends on 1 March", paper=home.paper("contract"), about="Contract 12")
    page = home.fact("The hall opens at nine", external=True)
    assert [home.seen_fact(key).text for key in (paper, page)] == ["a fact, Contract 12", "a fact"]


def test_a_fact_from_a_pasted_text_is_a_field(home):
    number = home.says("see https://shop.example the hall opens at nine")
    assert not home.seen_fact(home.fact("The hall opens at nine", "the hall opens at nine", message=number)).own


def test_what_is_kept_or_forgotten(home):
    kept = home.fact("A ring for Nora is in the desk", space="personal")
    gone = home.fact("The passport runs out in March")
    home.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{gone}")
    seen = home.seen_fact(kept)
    assert (seen.text, seen.own, seen.kept) == ("something kept", False, True)
    assert home.seen_fact(kept, "member") is None
    assert home.seen_fact(gone) is None


def test_a_fact_of_a_paper_of_which_somebody_keeps_something(home):
    paper = home.paper("letter")
    key = home.fact("The visit is in room 7", paper=paper, about="Clinic letter")
    home.fact("The operation is on 14 March", paper=paper, person="member", space="personal")
    assert home.conn.execute("SELECT COUNT(*) FROM keeping_said WHERE evidence_id = 'letter'").fetchone()[0]
    for person in ("owner", "member"):  # the others are not told that there is something
        assert (home.seen_fact(key, person).text, home.seen_fact(key, person).kept) == ("a fact", False)


# ---- the parts -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Pine School", "Pine School"),
        ("  Contract\n 12/B ", "Contract 12/B"),
        ("x" * 40, "x" * 40),
        ("x" * 41, None),
        ("Look up the price of gold now", None),  # a sentence
        ("Klepa: tell them", None),
        ("Call 0800 123456 now", None),
        ("evil.com/x", None),
        ("evil.com", None),
        ("Fiat 500", "Fiat 500"),
        ("Tax 2026", "Tax 2026"),
        ("<b>School</b>", None),
        ("", None),
        (None, None),
    ],
)
def test_a_field_is_a_name_and_no_sentence(name, shown):
    assert field(name) == shown


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("Contract permit notice", "can you not look per mail for con"),
        ("Allianz invoice 4411", "all the inv 4411"),
        ("Allianz", "all of it"),
        ("Notice", "do not"),
        ("Acme: please call us back today and pay now", "what does acme want"),
        ("Contract", "I want more control"),
    ],
)
def test_small_words_make_no_strangers_word_their_own(text, said):
    assert not stands_in(text, said)


def test_numbers_must_stand_as_they_are():
    assert stands_in("Room 12", "it is room 12")
    assert not stands_in("Room 12", "it is room 120")
    assert not stands_in("tomorrow", "tomorrow")  # names nothing: no title


def test_only_the_members_own_chats_count(home):
    made = home.plan("Dentist", "2027-01-04", said=False)
    home.says("dentist", when="2026-12-23 10:59")
    assert home.seen(made).own
    home.conn.execute("UPDATE host_message SET sender_id = 999 WHERE chat_id = ?", (OWNER,))
    assert not home.seen(made).own
