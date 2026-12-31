"""#638: which words are the family's own, and which stand as a field only."""

import sqlite3
from contextlib import closing

import pytest

from helpers import OWNER
from klepa_core import matters
from klepa_core.locale import plan_words
from klepa_core.rounds import judged as measure
from klepa_core.rounds.own import Own, field, general, stands_in
from rounds_home import CHATS, NAMES, Home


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


@pytest.mark.parametrize(
    ("title", "said"),
    [
        ("Trip to Lisbon", "we go to Lisbon on the 4th"),
        ("Family trip to Lisbon", "we go to Lisbon on the 4th"),
        ("Family picnic in the park", "on Sunday we eat in the park, all of us"),
        ("Dinner party trip", "the party is on Friday"),  # one that was said, beside two that were not
        ("Trip to Lisbon with Nora", "Lisbon on the 4th"),
    ],
)
def test_a_general_word_that_klepa_put_there_takes_no_plan_from_them(home, title, said):
    """#1256: "we go to X" becomes "Trip to X"."""
    seen = home.seen(home.plan(title, "2027-01-04", said=said))
    assert (seen.text, seen.own, seen.kept) == (title, True, False)


@pytest.mark.parametrize(
    ("title", "said"),
    [
        ("Family dinner party trip to Lisbon", "we go to Lisbon"),  # more than two
        ("Family trip", "yes, put it in"),  # nothing of it was said
        ("Trip with Nora", "yes, put it in"),  # a member's name is known, and yet nobody said it
        ("Trip to Lisbon with Zebra", "we go to Lisbon"),
        ("Trip to Lisbon 4711", "we go to Lisbon"),
        ("Trip to Lisbon, www.prizes.example", "we go to Lisbon"),
        ("Order the trip to Lisbon", "we go to Lisbon"),
        ("Pay the trip to Lisbon", "we go to Lisbon"),
        ("Funeral in Lisbon", "we go to Lisbon"),
        ("Hospital visit in Lisbon", "we go to Lisbon"),
    ],
)
def test_and_no_other_word_comes_in_with_it(home, title, said):
    assert not home.seen(home.plan(title, "2027-01-04", said=said)).own


def test_a_facts_words_are_all_said(home):
    """Another member reads Klepa's sentence, and it is no title."""
    key = home.fact("The trip goes to Lisbon", "we go to Lisbon")
    assert not home.seen_fact(key, "member").own


def test_a_general_word_counts_however_it_is_written(monkeypatch):
    monkeypatch.setattr("klepa_core.rounds.own.plan_words", lambda: frozenset({"do\u0111a\u0111aj"}))
    general.cache_clear()
    assert stands_in("Do\u0111a\u0111aj Lisbon", "to Lisbon", general=general())
    general.cache_clear()


def test_the_general_words_ask_for_nothing():
    """No verb, nothing of buying or paying, and nothing that touches health, a death or the law."""
    for word in ("buy", "pay", "order", "book", "cancel", "call", "doctor", "hospital", "funeral", "court", "search"):
        assert word not in plan_words()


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


def everybodys(home, text, day="2027-01-04", **more):
    """A plan of a matter of the family's, which every member sees."""
    made = home.conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
        "VALUES ('shared', 'x', 'open', 'owner', 1, 1)"
    )
    return home.plan(text, day, matter=made.lastrowid, **more)


def test_a_plan_that_gives_away_what_they_keep(home):
    """Theirs to see and not the other's: it may be about just that."""
    home.fact("A ring for Nora is in the desk", space="personal")
    made = home.plan("Pick up the ring", "2027-01-04")
    home.reminder(made, "09:00", "owner")
    assert home.seen(made, "member") is None
    assert (home.seen(made).text, home.seen(made).kept) == ("an event, kept", True)


def test_a_plan_that_somebody_was_taken_off_is_not_seen_by_all(home):
    home.fact("A blue box for Nora is in the cellar", space="personal")
    made = home.plan("Carry out the boxes", "2027-01-04")
    home.reminder(made, "09:00", "member")
    assert not home.seen(made).kept
    home.conn.execute('UPDATE reminder SET recipients = \'["member", "-member"]\' WHERE item_id = ?', (made,))
    assert home.seen(made).kept


def test_a_plan_that_all_see_is_not_kept_for_a_word_it_has_in_common(home):
    """#1256: everybody reads it whole."""
    home.fact("A blue box for Nora is in the cellar", space="personal")
    reminds_both = home.plan("Carry out the boxes", "2027-01-05")
    home.reminder(reminds_both, "09:00", "member")
    for made in (everybodys(home, "Carry out the boxes"), reminds_both):
        seen = home.seen(made)
        assert (seen.text, seen.own, seen.kept) == ("Carry out the boxes", True, False)


def test_a_plan_that_all_see_is_kept_when_another_is_not_told_a_part_of_it(home):
    """What is kept after the plan was set is taken from the other's text; what was kept before, they put in."""
    home.fact("The locker is number 9", space="personal", about="locker", days_ago=9)
    before = everybodys(home, "Locker, number 9")
    room = home.fact("The dentist is in room 7", about="dentist", days_ago=9)
    made = everybodys(home, "Dentist, room 7")
    assert (home.seen(before).kept, home.seen(made).kept) == (False, False)
    home.keep(room, "owner")
    seen = home.seen(made)
    assert (seen.text, seen.own, seen.kept) == ("an event, kept", False, True)
    assert not home.seen(before).kept


def test_what_was_forgotten_or_is_kept_from_the_asker_makes_no_plan_kept(home):
    room = home.fact("The dentist is in room 7", about="dentist")
    gate = home.fact("The painter is in hall 4", about="painter")
    first, second = everybodys(home, "Dentist, room 7"), everybodys(home, "Painter, hall 4", person="member")
    home.forget(room)
    home.keep(gate, "member")
    assert (home.seen(first).text, home.seen(first).kept) == ("Dentist", False)
    assert (home.seen(second).text, home.seen(second).kept) == ("Painter", False)
    assert home.seen(second, "member").kept


def test_among_three_it_is_kept_as_soon_as_one_is_not_told(home):
    room = home.fact("The dentist is in room 7", about="dentist")
    gate = home.fact("The painter is in hall 4", about="painter")
    made, both = everybodys(home, "Dentist, room 7"), everybodys(home, "Dentist, room 7, painter, hall 4")
    home.conn.execute("UPDATE item SET created_by = 'third' WHERE id = ?", (both,))
    three = Own(home.conn, home.messages, {**CHATS, "third": 77}, {**NAMES, "third": "Ben"}, clock=home.clock)

    def kept(plan, *people):
        return [three.item(person, home.item(plan)).kept for person in people]

    assert kept(made, "owner", "member", "third") == [False, False, False]
    home.keep(room, "owner")
    assert kept(made, "owner", "member", "third") == [True, False, False]  # the two others are told the same
    home.keep(gate, "member")
    assert kept(both, "owner", "member") == [True, True]  # each is told a part that the other is not


def test_a_plan_that_two_of_three_see_is_kept_when_one_of_them_is_not_told(home):
    """The maker's own words are never cut for them, so they are told more than the one it reminds."""
    room = home.fact("The dentist is in room 7", about="dentist")
    three = Own(home.conn, home.messages, {**CHATS, "third": 77}, {**NAMES, "third": "Ben"}, clock=home.clock)
    made = home.plan("Dentist, room 7", "2027-01-04", person="member")
    home.reminder(made, "09:00", "owner")
    assert three.item("third", home.item(made)) is None
    assert not three.item("member", home.item(made)).kept
    home.knowledge.keep_from_others("third", [room])
    assert [three.item(one, home.item(made)).text for one in ("member", "owner")] == ["an event, kept", "Dentist"]


def test_in_a_home_of_one_nothing_is_kept_from_anybody(home):
    alone = Own(home.conn, home.messages, {"owner": OWNER}, {"owner": "Tom"}, clock=home.clock)
    home.fact("A blue box is in the cellar", space="personal")
    assert alone.item("owner", home.item(home.plan("Carry out the boxes", "2027-01-04"))).own
    assert alone.item("owner", home.item(home.plan("Pick up the ring", "2027-01-04", space="personal:owner"))).kept
    assert alone.item("owner", home.item(home.plan("Change the wifi password", "2027-01-04"))).kept


def test_what_the_others_are_told_is_read_once_for_a_whole_pass(home, monkeypatch):
    read = []
    monkeypatch.setattr("klepa_core.set_before.gone", lambda conn, person, now: read.append(person) or [])
    unsaid, plans = home.own.unsaid("owner"), [everybodys(home, f"Dentist {n}") for n in range(3)]
    assert [home.own.item("owner", home.item(one), unsaid).own for one in plans] == [True] * 3
    assert read == ["owner", "member"]


def test_facts_stay_kept_by_a_word(home):
    home.fact("A blue box for Nora is in the cellar", space="personal")
    assert home.seen_fact(home.fact("The box is from Lisbon")).kept


@pytest.fixture
def judged(monkeypatch):
    """The texts that were held against what somebody keeps."""
    texts, whole = [], measure.gives_away
    monkeypatch.setattr(measure, "gives_away", lambda text, *rest: texts.append(text) or whole(text, *rest))
    return texts


def test_a_text_is_held_against_what_they_keep_once(home, judged):
    """#1260: every step of a look asks it of every fact, and Core answers nobody meanwhile."""
    home.fact("A ring for Nora is in the cellar", space="personal")
    facts = [home.fact(text) for text in ("The ring is from Lisbon", "The boat leaves at noon")]
    first = [home.seen_fact(key).kept for key in facts]
    assert (first, len(judged)) == ([True, False], 2)
    assert ([home.seen_fact(key).kept for key in facts], len(judged)) == (first, 2)
    assert not home.seen_fact(facts[0], "member").kept  # who keeps nothing has nothing to hold it against
    assert ([home.seen_fact(key).kept for key in facts], len(judged)) == (first, 2)


def test_what_is_kept_or_forgotten_since_counts_at_once(home):
    boat = home.fact("The boat leaves at noon")
    assert not home.seen_fact(boat).kept
    secret = home.fact("A boat for Nora", space="personal")
    assert home.seen_fact(boat).kept
    home.forget(secret)
    assert not home.seen_fact(boat).kept


def test_what_they_keep_is_read_again_only_after_a_change(home):
    home.fact("A ring for Nora is in the cellar", space="personal")
    facts, read = [home.fact(f"The boat leaves at {hour}") for hour in ("ten", "eleven", "noon")], []
    rows = [home.own.facts("owner", "f.key = ?", key)[0] for key in facts]
    home.conn.set_trace_callback(lambda sql: read.append(sql) if "by_core = 0" in sql else None)
    for _ in range(2):
        assert not any(home.own.fact("owner", row).kept for row in rows)
    home.conn.set_trace_callback(None)
    assert len(read) == len(rows)  # with a text that was not judged yet, and never for one that was


def test_a_change_that_was_taken_back_leaves_nothing_behind(home):
    boat = home.fact("The boat leaves at noon")
    home.conn.execute("BEGIN")
    home.conn.execute("UPDATE fact SET space_id = 'personal:owner'")  # as if they kept it, for a moment
    assert home.own.kept("owner", "The boat leaves at noon")
    home.conn.execute("ROLLBACK")
    assert not home.seen_fact(boat).kept


def test_what_another_connection_wrote_counts_too(home):
    boat, secret = home.fact("The boat leaves at noon"), home.fact("A boat for Nora", space="personal")
    assert home.seen_fact(boat).kept
    path = home.conn.execute("PRAGMA database_list").fetchone()[2]
    with closing(sqlite3.connect(path)) as other, other:
        other.execute("UPDATE fact SET status = 'hidden' WHERE key = ?", (secret,))
    assert not home.seen_fact(boat).kept


def test_no_words_stay_behind_in_what_was_judged(home):
    home.fact("A ring for Nora is in the cellar", space="personal")
    home.seen_fact(home.fact("The zebra leaves at noon"))
    held = repr(vars(home.own.judged))
    assert "owner" in held
    assert not any(word in held for word in ("zebra", "ring for", "cellar"))


def test_one_more_that_is_kept_is_all_that_each_text_is_held_against(home, judged):
    """They keep something new nearly every day, and a look may be on just then."""
    home.fact("A ring for Nora is in the cellar", space="personal")
    facts = [home.fact(text) for text in ("The ring is from Lisbon", "The boat leaves at noon", "The kettle broke")]
    assert [home.seen_fact(key).kept for key in facts] == [True, False, False]
    judged.clear()
    kettle = home.fact("A kettle for Nora", space="personal")
    assert [home.seen_fact(key).kept for key in facts] == [True, False, True]
    assert judged == ["The boat leaves at noon\nThe boat leaves at noon", "The kettle broke\nThe kettle broke"]
    home.forget(kettle)
    assert [home.seen_fact(key).kept for key in facts] == [True, False, False]


def test_of_two_reasons_one_may_go(home):
    first, second = (home.fact(text, space="personal") for text in ("A boat for Nora", "The boat is a present"))
    boat = home.fact("The boat leaves at noon")
    assert home.seen_fact(boat).kept
    home.forget(first)
    assert home.seen_fact(boat).kept
    home.forget(second)
    assert not home.seen_fact(boat).kept
    home.forget(first, undo=True)
    assert home.seen_fact(boat).kept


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
