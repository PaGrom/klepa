"""The looks at a watched page (#1125): when, what each comes to, and that it must be so twice."""

import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.links.look import Look
from klepa_core.links.price import Own
from klepa_core.locale import load_locale
from klepa_core.watch import clock as module
from klepa_core.watch import store
from klepa_core.watch.clock import Watching, next_slot
from klepa_core.watch.place import Page, Place, mark, place_of
from klepa_core.watch.say import Saying

ZONE = ZoneInfo("Europe/Berlin")
QUIET = (time(23), time(8))
NOW = datetime(2027, 1, 15, 9, 30, tzinfo=ZONE).timestamp()
DAY, MINUTE = 86_400.0, 60.0
CHAIR = ("Armchair Oslo", "A chair of oak", "249 €", "Into the basket")
ADDRESS = "https://example.org/chair"


def eur(price, there=True):
    return Own(price, "EUR", there)


def seen(*lines, own=None, site="example.org", ending="ok"):
    return Look(ending, site, "Armchair Oslo", "", "\n".join(lines), own)


class Stand:
    def __init__(self, core_db):
        cfg, self.conn, _ = core_db
        self.now, self.paused, self.having, self.on, self.part = NOW, False, {"member", "owner"}, True, 10.0
        self.pages, self.opened, self.answers, self.asked, self.meanwhile = {}, [], [], [], None
        self.events = EventLog(self.conn)
        self.chats = {member.person_id: member.telegram_id for member in cfg.members}
        outbox = Outbox(self.conn, None, self.events)
        self.say = Saying(self.conn, outbox, load_locale("en"), self.chats, self.events, clock=lambda: self.now)
        self.watching = Watching(
            self.conn,
            self.say,
            self.judge,
            self.events,
            has=lambda person: person in self.having,
            paused=lambda: self.paused,
            used=self.used,
            forbidden=("api.telegram.org",),
            zone=ZONE,
            quiet=QUIET,
            look=self.look,
            online=self.online,
            clock=lambda: self.now,
        )

    async def used(self):
        return self.part

    async def online(self):
        return self.on

    async def look(self, url, *, question, whole, events, forbidden):
        assert (question, whole, forbidden) == (None, True, ("api.telegram.org",))
        self.opened.append(url)
        if self.meanwhile is not None:
            self.meanwhile()
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    async def judge(self, person, text, count, until, accept):
        self.asked.append(text)
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            return answer, ""
        state, *wanted = answer
        numbered = [line.split(". ", 1)[1] for line in text.split("\n") if line.split(". ")[0].isdigit()]
        lines = [numbered.index(line) + 1 for line in wanted]
        assert len(numbered) == count
        assert accept(state, lines) is None, accept(state, lines)
        return "ok", json.dumps([state, lines])

    def add(
        self, lines=CHAIR, own=None, chosen=(2,), what="price", below=236.55, address=ADDRESS, person="member", **more
    ):
        self.pages[address] = seen(*lines, own=own)
        place = place_of(Page(tuple(lines), own), list(chosen), what)
        assert isinstance(place, Place)
        given = {"words": "tell me when it is cheaper", "until": self.now + 90 * DAY, "next_at": self.now, **more}
        return store.add(
            self.conn, person=person, message=7, address=address, title="Armchair Oslo", host="example.org",
            what=what, below=below, place=place, lines=lines, now=self.now, **given,
        )  # fmt: skip

    def row(self, watch):
        return self.conn.execute("SELECT * FROM watch WHERE id = ?", (watch,)).fetchone()

    def sent(self):
        rows = self.conn.execute("SELECT idempotency_key, chat_id, payload FROM outbound ORDER BY id").fetchall()
        return [(row[0], row[1], json.loads(row[2])) for row in rows]

    async def next(self, watch):
        """Its next look, at its time."""
        at = self.row(watch)["next_at"]
        self.now = max(self.now, at)
        before = len(self.opened)
        await self.watching.tick()
        assert len(self.opened) == before + 1
        return self.row(watch)


@pytest.fixture
def stand(core_db):
    return Stand(core_db)


def at(day, hour, minute=0):
    return datetime(2027, 1, day, hour, minute, tzinfo=ZONE).timestamp()


def changed(new, own=None, old="249 €"):
    return seen(*(new if line == old else line for line in CHAIR), own=own)


# --- when ---


def test_four_times_a_day_outside_the_quiet_hours():
    moment, found = at(15, 0), []
    for _ in range(5):
        moment = next_slot(moment, 45, QUIET, ZONE)
        found.append(datetime.fromtimestamp(moment, ZONE).strftime("%d %H:%M"))
    assert found == ["15 09:00", "15 13:00", "15 17:00", "15 21:00", "16 09:00"]


def test_each_by_its_number_a_little_later_and_all_before_the_quiet_hours():
    firsts = {next_slot(at(15, 0), watch, QUIET, ZONE) for watch in range(45)}
    assert len(firsts) == 45
    assert max(firsts) - min(firsts) < 45 * MINUTE
    for quiet in ((time(23), time(8)), (time(0, 30), time(9)), (time(20), time(10)), (time(8), time(8))):
        moment = at(15, 0)
        for _ in range(9):
            moment = next_slot(moment, 44, quiet, ZONE)
            assert not module.in_quiet_hours(datetime.fromtimestamp(moment, ZONE), quiet, ZONE)


def test_a_look_that_came_late_is_not_followed_by_another_at_once():
    assert next_slot(at(15, 12, 30), 45, QUIET, ZONE) == at(15, 17)


async def test_a_missed_look_is_made_up_for_once(stand):
    watch = stand.add(own=eur("249"))
    stand.now += 3 * DAY
    await stand.watching.tick()
    await stand.watching.tick()
    assert stand.opened == [ADDRESS]
    assert stand.row(watch)["next_at"] > stand.now + 3600


@pytest.mark.parametrize("what", ["paused", "quiet"])
async def test_while_paused_or_in_the_quiet_hours_nothing_is_opened(stand, what):
    stand.add()
    if what == "paused":
        stand.paused = True
    else:
        stand.now = at(16, 3)
    await stand.watching.tick()
    assert stand.opened == []
    stand.paused, stand.now = False, at(16, 9)
    await stand.watching.tick()
    assert stand.opened == [ADDRESS]


async def test_a_pause_in_the_middle_of_a_round_opens_no_further_page(stand):
    first, second = stand.add(address="https://example.org/a"), stand.add()
    stand.meanwhile = lambda: setattr(stand, "paused", True)
    await stand.watching.tick()
    assert stand.opened == ["https://example.org/a"]
    assert stand.row(first)["next_at"] > stand.now
    assert stand.row(second)["next_at"] == stand.now  # still due


# --- by the page's own price: no run ---


async def test_cheaper_twice_and_it_waits_to_be_told(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = changed("199 €", eur("199"))
    row = await stand.next(watch)
    assert (row["state"], row["next_at"], row["tell"]) == ("on", stand.now + 10 * MINUTE, None)
    row = await stand.next(watch)
    assert (row["state"], row["tell"], row["next_at"]) == ("so", "so", None)
    assert json.loads(row["so"]) == {
        "lines": ["199 €"],
        "was": ["249 €"],
        "price": "199",
        "before": "249",
        "cur": "EUR",
    }
    assert stand.asked == []
    await stand.watching.tick()
    assert len(stand.opened) == 2


async def test_a_slip_of_the_shop_tells_nobody_anything(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = changed("1,99 €", eur("1.99"))
    await stand.next(watch)
    stand.pages[ADDRESS] = seen(*CHAIR, own=eur("249"))
    row = await stand.next(watch)
    assert (row["state"], row["so_at"], row["so"], row["tell"]) == ("on", None, None, None)
    assert row["next_at"] > stand.now + 3600
    stand.pages[ADDRESS] = changed("1,99 €", eur("1.99"))  # and if it comes again it is looked at twice again
    assert (await stand.next(watch))["so_at"] is not None


async def test_the_data_went_back_and_the_line_did_not_is_not_so_twice(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = changed("199 €", eur("199"))
    await stand.next(watch)
    stand.pages[ADDRESS] = changed("199 €", eur("249"))
    stand.answers = [("not_yet", "199 €")]  # Core can tell by itself no more, so a run judges it at once
    row = await stand.next(watch)
    assert (row["state"], row["so_at"], row["so"], row["tell"]) == ("on", None, None, None)
    for _ in range(3):
        assert (await stand.next(watch))["so_at"] is None  # and Core does not say it after all
    assert len(stand.asked) == 1


async def test_what_a_run_did_not_take_for_the_price_is_never_said_by_core(stand):
    watch = stand.add(own=eur("249"))
    club = ("Armchair Oslo", "249 € regular price", "199 € with the club card", "Into the basket")
    stand.pages[ADDRESS] = seen(*club, own=eur("199"))
    stand.answers = [("not_yet", "249 € regular price", "199 € with the club card")]
    for _ in range(6):
        row = await stand.next(watch)
        assert (row["state"], row["so_at"]) == ("on", None)
    assert len(stand.asked) == 1


async def test_back_at_the_old_price_asks_nobody(stand):
    watch = stand.add(own=eur("249"))
    for price in ("239", "249", "239", "249"):
        stand.pages[ADDRESS] = changed(f"{price} €", eur(price))
        row = await stand.next(watch)
        assert Place.read(row["place"]).lines == (f"{price} €",)
    assert stand.asked == []
    stand.pages[ADDRESS] = changed("199 €", eur("199"))
    assert (await stand.next(watch))["so_at"] is not None


async def test_a_button_that_stood_elsewhere_is_found_when_it_comes_to_the_thing(stand):
    far = [f"Line {n}" for n in range(20)]
    lamp = ("Lamp", "Sold out", "Tell me", *far, "Chair", "Buy")
    watch = stand.add(lines=lamp, chosen=(1,), what="stock", below=None)
    stand.pages[ADDRESS] = seen("Lamp", "Tell me", *far, "Chair", "Buy")
    stand.answers = [("not_yet",)]
    await stand.next(watch)
    await stand.next(watch)
    assert len(stand.asked) == 1
    stand.pages[ADDRESS], stand.answers = seen("Lamp", "Buy", "Tell me", *far, "Chair", "Buy"), [("so", "Buy")]
    await stand.next(watch)
    while (row := stand.row(watch))["state"] == "on":
        row = await stand.next(watch)
    assert row["tell"] == "so"


async def test_sold_out_ten_minutes_later_is_not_so_twice(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = changed("199 €", eur("199"))
    await stand.next(watch)
    stand.pages[ADDRESS] = changed("199 €", eur("199", False))
    row = await stand.next(watch)
    assert (row["state"], row["so_at"], row["tell"], stand.asked) == ("on", None, None, [])


async def test_a_day_that_was_gone_ten_minutes_later_counts_as_new_when_it_comes_back(stand):
    dates = ("Festival", "The dates will follow", *(f"Line {n}" for n in range(20)))
    watch = stand.add(lines=dates, chosen=(1,), what="words", below=None)
    stand.answers = [("so", "12 June 2027"), ("so", "12 June 2027")]
    stand.pages[ADDRESS] = seen(*dates, "12 June 2027")
    await stand.next(watch)
    stand.pages[ADDRESS] = seen(*dates)
    await stand.next(watch)
    stand.pages[ADDRESS] = seen(*dates, "12 June 2027")
    await stand.next(watch)
    assert (await stand.next(watch))["tell"] == "so"


async def test_dearer_and_then_a_little_cheaper_is_noted_and_asks_nobody(stand):
    watch = stand.add(own=eur("249"))
    for price in ("299", "240"):
        stand.pages[ADDRESS] = changed(f"{price} €", eur(price))
        row = await stand.next(watch)
        assert (row["state"], row["so_at"], Place.read(row["place"]).own) == ("on", None, eur(price))
    assert stand.asked == []


async def test_data_that_is_old_never_says_cheaper_against_the_line(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = seen(*CHAIR, own=eur("199"))
    for _ in range(3):
        row = await stand.next(watch)
        assert (row["state"], row["so_at"]) == ("on", None)
    assert stand.asked == []


async def test_data_that_is_old_hides_no_lower_price(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = changed("199 €", eur("249"))
    stand.answers = [("so", "199 €")]
    await stand.next(watch)
    row = await stand.next(watch)
    assert (row["state"], len(stand.asked)) == ("so", 1)
    assert json.loads(row["so"])["lines"] == ["199 €"]


# --- by a run ---


async def test_so_by_a_run_and_ten_minutes_later_the_line_still_stands(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = changed("199 €")
    stand.answers = [("so", "199 €")]
    row = await stand.next(watch)
    assert (row["state"], row["runs"], row["next_at"]) == ("on", 1, stand.now + 10 * MINUTE)
    assert (await stand.next(watch))["tell"] == "so"
    assert len(stand.asked) == 1


async def test_a_line_that_was_gone_ten_minutes_later_counts_as_new_when_it_comes_back(stand):
    watch = stand.add()
    stand.answers = [("so", "199 €"), ("so", "199 €")]
    stand.pages[ADDRESS] = changed("199 €")
    await stand.next(watch)
    stand.pages[ADDRESS] = seen(*CHAIR)
    assert (await stand.next(watch))["so_at"] is None
    stand.pages[ADDRESS] = changed("199 €")
    await stand.next(watch)
    assert len(stand.asked) == 2
    assert (await stand.next(watch))["tell"] == "so"


async def test_not_yet_and_the_lines_it_names_are_the_place(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = changed("245 €")
    stand.answers = [("not_yet", "245 €")]
    row = await stand.next(watch)
    assert Place.read(row["place"]).lines == ("245 €",)
    await stand.next(watch)
    assert len(stand.asked) == 1  # of the same page nobody is asked again


async def test_not_yet_without_a_line_keeps_what_still_stands(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = seen(*CHAIR, "Only today")
    stand.answers = [("not_yet",), ("not_yet",)]
    assert Place.read((await stand.next(watch))["place"]).lines == ("249 €",)
    stand.pages[ADDRESS] = seen("Armchair Oslo", "Into the basket")
    place = Place.read((await stand.next(watch))["place"])
    assert place.lines == ("249 €",)  # where it was, for whatever comes there
    await stand.next(watch)
    assert len(stand.asked) == 2


async def test_a_stock_that_turned_in_the_data_is_asked_for_once(stand):
    lamp = ("Lamp", "Sold out")
    watch = stand.add(lines=lamp, own=eur("20", False), chosen=(1,), what="stock", below=None)
    stand.pages[ADDRESS] = seen(*lamp, own=eur("20", True))
    stand.answers = [("not_yet", "Sold out")]
    for there in (True, True, False, True, False, True):  # by turns, and each was judged once
        stand.pages[ADDRESS] = seen(*lamp, own=eur("20", there))
        await stand.next(watch)
    assert (len(stand.asked), stand.answers) == (1, [])


async def test_a_stock_by_the_data_alone_must_stand_there_twice(stand):
    lamp = ("Lamp", "Sold out")
    watch = stand.add(lines=lamp, own=eur("20", False), chosen=(1,), what="stock", below=None)
    stand.pages[ADDRESS], stand.answers = seen(*lamp, own=eur("20", True)), [("so",)]
    assert (await stand.next(watch))["so_at"] is not None
    stand.pages[ADDRESS] = seen(*lamp, own=eur("20", False))  # sold out again, ten minutes later
    row = await stand.next(watch)
    assert (row["so_at"], row["tell"]) == (None, None)
    stand.pages[ADDRESS], stand.answers = seen(*lamp, own=eur("20", True)), [("so",)]
    while (await stand.next(watch))["so_at"] is None:
        pass
    assert (await stand.next(watch))["tell"] == "so"


async def test_a_person_who_asks_goes_first_and_the_run_is_done_again(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = changed("199 €")
    stand.answers = ["later", ("so", "199 €")]
    row = await stand.next(watch)
    assert (row["runs"], row["next_at"], row["so_at"]) == (0, stand.now + 10 * MINUTE, None)
    assert (await stand.next(watch))["so_at"] == stand.now


@pytest.mark.parametrize("ending", ["paused", "off"])
async def test_a_run_that_was_not_let_is_none_of_the_days_two(stand, ending):
    watch = stand.add()
    stand.pages[ADDRESS], stand.answers = changed("199 €"), [ending]
    assert (await stand.next(watch))["runs"] == 0


@pytest.mark.parametrize("ending", ["busy", "nothing"])
async def test_a_run_that_failed_is_done_again_at_the_next_look(stand, ending):
    watch = stand.add()
    stand.pages[ADDRESS] = changed("199 €")
    stand.answers = [ending, ("so", "199 €")]
    row = await stand.next(watch)
    assert (row["runs"], row["so_at"], row["asks_at"]) == (1, None, stand.now)
    assert row["next_at"] > stand.now + 3600
    assert (await stand.next(watch))["so_at"] == stand.now


# --- pages that are never the same: a look costs nothing once all of it was judged ---

NOTES = ("Delivery 4,95 €", "Free delivery from 50 €", "Today: 5 € off with the app")
DETAILS = tuple(f"Detail {n}" for n in range(12))
ROW = (("Cushion", "19,99 €"), ("Rug", "24,99 €"), ("Vase", "19,99 €"), ("Lamp", "29,99 €"))
SOME = (("Cushion", "Sold out"), ("Rug", "Into the basket"))


@pytest.mark.parametrize(
    ("page", "chosen", "what", "below", "data", "most"),
    [
        (lambda n: ("Chair", "Of oak", "249 €", NOTES[n % 3], "Into the basket"), 2, "price", 236.55, None, 2),
        (lambda n: ("Chair", "Of oak", "249 €", NOTES[n % 3], "Into the basket"), 2, "price", 236.55, "249", 2),
        (lambda n: ("Throw", "19,99 €", "Buy", *DETAILS, "Others", *ROW[n % 4], *ROW[(n + 1) % 4]), 1, "price", 18.99,
         None, 0),
        (lambda n: ("Throw", "19,99 €", "Buy", *DETAILS, "Others", *ROW[n % 4], *ROW[(n + 1) % 4]), 1, "price", 18.99,
         "19.99", 0),
        (lambda n: ("Throw", "Sold out", *DETAILS, "Others", *SOME[n % 2]), 1, "stock", None, None, 0),
        (lambda n: ("Chair", "Of oak", "199 € with the club card", NOTES[n % 3], "Buy"), 2, "price", 200.5, None, 3),
        (lambda n: ("Chair", "249 €", f"Order in {n % 24} h {n * 7 % 60} min", "Buy"), 1, "price", 236.55, None, 6),
        (lambda n: ("Chair", "249 €", f"Order in {n % 24} h {n * 7 % 60} min", "Buy"), 1, "price", 236.55, "249", 6),
        (lambda n: ("Chair", f"4,7 ({1201 + n})", "249 €", "Buy"), 2, "price", 236.55, None, 3),
        (lambda n: ("Chair", f"4,7 ({1201 + n})", "249 €", "Buy"), 2, "price", 236.55, "249", 3),
        (lambda n: ("Lamp", "Sold out", f"{n * 13} people wait", "Buy"), 1, "stock", None, None, 3),
        (lambda n: ("Festival", "The dates follow", f"{300 - n} days to go"), 1, "words", None, None, 3),
        (lambda n: ("Chair", "199 € with the club card", f"{n * 13} people look", "Buy"), 1, "price", 200.5, None, 6),
        (lambda n: ("Chair", ("Only today", "Much loved")[n % 2], "Into the basket"), 1, "stock", None, None, 3),
    ],
)  # fmt: skip
async def test_a_row_that_turns_is_judged_a_few_times_and_then_no_more(stand, page, chosen, what, below, data, most):
    own = eur(data) if data else None
    watch = stand.add(lines=page(0), own=own, chosen=(chosen,), what=what, below=below)
    stand.answers = [("not_yet",)] * 90
    for number in range(1, 41):
        stand.pages[ADDRESS] = seen(*page(number), own=own)
        await stand.next(watch)
    assert len(stand.asked) <= most


async def test_her_own_button_and_anothers_turn_at_the_same_look(stand):
    """As many lines say "sold out" as before."""
    watch = stand.add(
        lines=("Lamp Nora", "Sold out", *DETAILS, "Lamp Vera", "Buy"), chosen=(1,), what="stock", below=None
    )
    stand.pages[ADDRESS] = seen("Lamp Nora", "Buy", *DETAILS, "Lamp Vera", "Sold out")
    stand.answers = [("so", "Buy")]
    assert (await stand.next(watch))["so_at"] is not None


@pytest.mark.parametrize("button", ["Sold out", "Tell me"])
async def test_cheaper_and_the_button_far_below_says_something_that_stood_elsewhere(stand, button):
    """Core says it alone only when nothing else on the page is another one; and the run is shown the button."""
    page = ("Chair", "249 €", *DETAILS, "Buy", "Others", "Stool", button)
    watch = stand.add(lines=page, own=eur("249", None), chosen=(1,))
    now = ("Chair", "199 €", *DETAILS, button, "Others", "Stool", button)
    stand.pages[ADDRESS], stand.answers = seen(*now, own=eur("199", None)), [("not_yet", "199 €")]
    assert (await stand.next(watch))["so_at"] is None
    assert stand.asked[0].count(f". {button}") == 2
    for _ in range(4):
        assert (await stand.next(watch))["so_at"] is None
    assert len(stand.asked) == 1


# --- the bounds ---


async def test_two_runs_a_day_for_a_page(stand):
    watch = stand.add()
    stand.answers = [("not_yet", "248 €"), ("not_yet", "247 €"), ("not_yet", "245 €")]
    for price in ("248 €", "247 €", "246 €"):
        stand.pages[ADDRESS] = changed(price)
        row = await stand.next(watch)
    assert (len(stand.asked), row["runs"], row["asks_at"]) == (2, 2, stand.now)
    stand.pages[ADDRESS] = changed("245 €")
    while len(stand.asked) < 3:
        row = await stand.next(watch)
    assert datetime.fromtimestamp(stand.now, ZONE).day == 16
    assert (row["runs"], row["asks_at"]) == (1, None)


async def test_six_runs_a_day_for_a_person_and_who_waits_longest_goes_first(stand):
    watches = [stand.add(address=f"https://example.org/{number}") for number in range(5)]
    theirs = stand.add(address="https://example.org/theirs", person="owner")
    stand.answers = [("not_yet",)] * 20
    today = datetime.fromtimestamp(NOW, ZONE).date().isoformat()
    stand.conn.execute("UPDATE watch SET runs = 1, runs_day = ?", (today,))  # five of the member's six
    stand.conn.execute("UPDATE watch SET asks_at = ? WHERE id = ?", (NOW - 5, watches[4]))
    for address in stand.pages:
        stand.pages[address] = changed("248 €")
    await stand.watching.tick()
    runs = [stand.row(watch)["runs"] for watch in (*watches, theirs)]
    assert runs == [1, 1, 1, 1, 2, 2]


@pytest.mark.parametrize(("part", "asked"), [(85.0, 1), (85.1, 0), (None, 1)])
async def test_above_85_percent_of_the_five_hours_the_judging_waits(stand, part, asked):
    watch = stand.add()
    stand.pages[ADDRESS], stand.part, stand.answers = changed("199 €"), part, [("so", "199 €")]
    row = await stand.next(watch)
    assert (len(stand.asked), row["runs"]) == (asked, asked)


async def test_lines_for_which_there_was_no_room_wait_as_new(stand):
    watch = stand.add(lines=("Festival", "The dates will follow"), chosen=(1,), what="words", below=None)
    noise = [f"Nothing that helps anybody, number {n} " + "and so on " * 20 for n in range(60)]
    stand.pages[ADDRESS] = seen("Festival", *noise)
    stand.answers = [("not_yet",)] * 9
    row = await stand.next(watch)
    first = json.loads(row["seen"])
    assert mark(noise[0]) in first
    assert mark(noise[-1]) not in first
    assert row["asks_at"] == NOW
    row = await stand.next(watch)
    assert f". {noise[0].strip()}" not in stand.asked[1].partition("what stands around it")[0]
    second = json.loads(row["seen"])
    assert set(first) < set(second)
    while row["asks_at"] is not None:
        row = await stand.next(watch)
    assert {mark(line) for line in noise} <= set(json.loads(row["seen"]))


async def test_a_line_is_forgotten_thirty_days_after_it_stood_there_last(stand):
    watch = stand.add()
    marks = {mark("old"): "2026-12-10", mark("younger"): "2027-01-10", **json.loads(stand.row(watch)["seen"])}
    stand.conn.execute("UPDATE watch SET seen = ?", (json.dumps(marks),))
    kept = json.loads((await stand.next(watch))["seen"])
    assert mark("old") not in kept
    assert mark("younger") in kept
    assert kept[mark("249 €")] == "2027-01-15"


# --- when the page does not open ---


@pytest.mark.parametrize("bad", ["unreachable", "shut", "nothing", "file", "one_time", "refused", "host", "walled"])
async def test_after_three_days_and_six_looks_she_says_so_once_and_looks_once_a_day(stand, bad):
    watch = stand.add()
    good = stand.pages[ADDRESS]
    stand.pages[ADDRESS] = seen(ending=bad)
    if bad == "host":
        stand.pages[ADDRESS] = seen(*CHAIR, site="parked.example")
    if bad == "walled":
        stand.pages[ADDRESS], stand.answers = seen("Are you human?"), [("walled",)]
    told = None
    while told is None:
        row = await stand.next(watch)
        told = row["tell"]
    assert (told, row["state"]) == ("unread", "on")
    assert row["failed"] >= 6
    assert stand.now >= NOW + 3 * DAY
    stand.conn.execute("UPDATE watch SET tell = NULL")  # part 3 told it
    before = datetime.fromtimestamp(stand.now, ZONE).date()
    row = await stand.next(watch)
    assert datetime.fromtimestamp(stand.now, ZONE).date() == before + timedelta(days=1)
    assert row["tell"] is None
    assert len(stand.asked) == (bad == "walled")  # the same wall is judged once
    stand.pages[ADDRESS] = good
    row = await stand.next(watch)
    assert (row["failed"], row["unread_told_at"], row["tell"], row["state"]) == (0, None, None, "on")


async def test_few_looks_in_a_long_time_are_not_enough_to_say_so(stand):
    """The Mac slept for most of it."""
    watch = stand.add()
    stand.pages[ADDRESS] = seen(ending="unreachable")
    await stand.next(watch)
    stand.now += 5 * DAY
    row = await stand.next(watch)
    assert (row["failed"], row["tell"]) == (2, None)


async def test_it_opens_again_before_anybody_was_told(stand):
    watch = stand.add()
    good, stand.pages[ADDRESS] = stand.pages[ADDRESS], seen(ending="unreachable")
    while stand.row(watch)["tell"] is None:
        await stand.next(watch)
    stand.pages[ADDRESS] = good
    assert (await stand.next(watch))["tell"] is None


@pytest.mark.parametrize("state", ["walled", "not_here"])
async def test_a_wall_that_is_another_one_each_time(stand, state):
    """ "Ray ID: 8f3a" on a wall, other offers on a page that says "not found": no such page was read."""
    watch = stand.add()
    stand.answers, looks = [(state,)] * 40, 0
    while stand.row(watch)["tell"] is None:
        looks += 1
        stand.pages[ADDRESS] = seen("Are you human?", f"Ray ID: {looks}a")
        row = await stand.next(watch)
    days = (stand.now - NOW) / DAY
    if state == "not_here":
        assert (row["why"], row["tell"]) == ("gone", "gone")
        assert days < 2
        return
    assert row["tell"] == "unread"
    assert 3 <= days < 5
    for number in range(3):  # and from then on once a day
        stand.pages[ADDRESS] = seen("Are you human?", f"Ray ID: {number}b")
        before = stand.now
        row = await stand.next(watch)
        assert stand.now - before > 12 * 3600
        assert (row["unread_told_at"] is not None, row["asks_at"]) == (True, None)
    stand.part = 90.0  # also when nobody may judge it
    stand.pages[ADDRESS] = seen("Are you human?", "Ray ID: last")
    row = await stand.next(watch)
    assert row["next_at"] - stand.now > 12 * 3600


async def test_gone_on_two_days_that_do_not_follow_each_other(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = seen(ending="gone")
    await stand.next(watch)
    stand.now += 2 * DAY
    row = await stand.next(watch)
    assert (row["state"], row["gone_on"]) == ("on", "2027-01-17")


async def test_a_page_without_a_line_is_not_read(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = seen()
    row = await stand.next(watch)
    assert (row["failed"], Place.read(row["place"]).lines) == (1, ("249 €",))


async def test_without_the_internet_no_look_counts_as_failed(stand):
    watch = stand.add()
    stand.pages[ADDRESS], stand.on = seen(ending="unreachable"), False
    for _ in range(20):
        row = await stand.next(watch)
    assert (row["failed"], row["tell"]) == (0, None)


@pytest.mark.parametrize("how", ["gone", "not_here"])
async def test_not_there_on_two_days_running_and_it_is_over(stand, how):
    watch = stand.add()
    stand.pages[ADDRESS] = seen(ending="gone") if how == "gone" else seen("Lamps", "20 €")
    stand.answers = [("not_here",)]
    row = await stand.next(watch)
    assert (row["state"], row["gone_on"]) == ("on", "2027-01-15")
    while row["state"] == "on":
        row = await stand.next(watch)
    assert datetime.fromtimestamp(stand.now, ZONE).day == 16
    assert (row["state"], row["why"], row["tell"], row["ended_at"]) == ("ended", "gone", "gone", stand.now)
    assert row["title"] == "Armchair Oslo"  # what is told of it
    assert len(stand.asked) == (how == "not_here")


async def test_there_again_on_the_next_day_and_it_goes_on(stand):
    watch = stand.add()
    good, stand.pages[ADDRESS] = stand.pages[ADDRESS], seen(ending="gone")
    await stand.next(watch)
    stand.pages[ADDRESS] = good
    assert (await stand.next(watch))["gone_on"] is None


async def test_the_second_look_found_no_page_and_the_next_one_decides(stand):
    watch = stand.add(own=eur("249"))
    stand.pages[ADDRESS] = changed("199 €", eur("199"))
    await stand.next(watch)
    stand.pages[ADDRESS] = seen(ending="unreachable")
    row = await stand.next(watch)
    assert (row["so_at"], row["failed"]) == (NOW, 1)
    stand.pages[ADDRESS] = changed("199 €", eur("199"))
    assert (await stand.next(watch))["tell"] == "so"


async def test_the_last_day_is_over(stand):
    watch = stand.add(until=NOW + DAY)
    stand.now = NOW + DAY
    await stand.watching.tick()
    row = stand.row(watch)
    assert (row["state"], row["why"], row["tell"], row["words"]) == (
        "ended",
        "day",
        "day",
        "tell me when it is cheaper",
    )
    assert stand.opened == []


# --- what happens meanwhile ---


async def test_stopped_while_the_page_opens_or_the_run_judges(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = changed("199 €")
    stand.meanwhile = lambda: store.end(stand.conn, watch, "stopped", None, stand.now)
    await stand.next(watch)
    assert (stand.row(watch)["state"], stand.row(watch)["place"], stand.asked) == ("stopped", None, [])
    again, stand.meanwhile = stand.add(), None
    stand.pages[ADDRESS] = changed("199 €")
    judge = stand.watching.judge

    async def and_stops(*given):
        store.end(stand.conn, again, "stopped", None, stand.now)
        stand.answers = [("so", "199 €")]
        return await judge(*given)

    stand.watching.judge = and_stops
    await stand.next(again)
    its = stand.row(again)
    assert (its["state"], its["so"], its["seen"], its["next_at"]) == ("stopped", None, None, None)


async def test_stopped_while_a_look_fails_stays_as_it_is(stand):
    watch = stand.add()
    stand.meanwhile = lambda: store.end(stand.conn, watch, "stopped", None, stand.now)
    stand.pages[ADDRESS] = ValueError("x")
    await stand.next(watch)
    assert (stand.row(watch)["state"], stand.row(watch)["next_at"]) == ("stopped", None)


async def test_stopped_while_the_limit_is_looked_up_sends_nothing(stand):
    watch = stand.add()
    stand.pages[ADDRESS] = changed("199 €")

    async def used():
        store.end(stand.conn, watch, "stopped", None, stand.now)
        return 10.0

    stand.watching.used = used
    await stand.next(watch)
    assert stand.asked == []


async def test_one_that_fails_holds_no_other_up_and_no_word_of_it_is_in_the_log(stand, caplog):
    bad, good = stand.add(address="https://example.org/a"), stand.add()
    stand.pages["https://example.org/a"] = ValueError("SECRET https://example.org/a")
    await stand.watching.tick()
    assert stand.opened == ["https://example.org/a", ADDRESS]
    assert stand.row(bad)["next_at"] > stand.now
    assert stand.row(good)["next_at"] > stand.now
    logged = " ".join(str(tuple(row)) for row in stand.conn.execute("SELECT * FROM event_log"))
    assert "watch_failed" in logged
    for word in ("SECRET", "example.org", "Armchair", "cheaper"):
        assert word not in logged + caplog.text


# --- links taken away, and a restore ---


async def test_links_taken_away_end_all_of_theirs_and_they_are_told_once(stand):
    mine, other, theirs = stand.add(), stand.add(address="https://example.org/b"), stand.add(person="owner")
    stand.having.discard("member")
    await stand.watching.tick()
    await stand.watching.tick()
    for watch in (mine, other):
        row = stand.row(watch)
        assert (row["state"], row["why"], row["words"], row["address"]) == ("ended", "owner", None, None)
    assert stand.row(theirs)["state"] == "on"
    [(_, chat, said)] = stand.sent()
    assert (chat, said["text"]) == (
        stand.chats["member"],
        "Links were turned off for you, so I watch no pages any more.",
    )


async def test_links_taken_away_at_night_are_told_in_the_morning(stand):
    stand.add()
    stand.having.clear()
    stand.now = at(16, 3)
    await stand.watching.tick()
    assert stand.row(1)["state"] == "ended"
    [row] = stand.conn.execute("SELECT next_attempt_at FROM outbound").fetchall()
    assert row[0] == at(16, 8)


async def test_links_taken_away_with_nothing_watched_are_told_by_nobody(stand):
    store.end(stand.conn, stand.add(), "stopped", None, NOW)
    stand.having.clear()
    await stand.watching.tick()
    assert stand.sent() == []


async def restored(stand):
    for number, host in enumerate(("example.org", "example.org", "festival.example")):
        watch = stand.add(address=f"https://{host}/{number}")
        stand.conn.execute("UPDATE watch SET host = ? WHERE id = ?", (host, watch))
    stand.add(person="owner")
    store.after_restore(stand.conn, stand.now)
    await stand.watching.tick()
    await stand.watching.tick()
    return stand.sent()


async def test_after_a_restore_each_hears_the_sites_alone_and_nothing_is_opened(stand):
    told = await restored(stand)
    assert {chat for _, chat, _ in told} == set(stand.chats.values())
    assert len(told) == 2
    [text] = [said["text"] for _, chat, said in told if chat == stand.chats["member"]]
    assert text == (
        "I was restored from a backup, and for now I watch no pages:\n• example.org\n• festival.example\n\n"
        "Shall I go on?"
    )
    assert stand.opened == []
    assert stand.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'watch_restored'").fetchone()[0] == 2


async def test_restored_at_night_is_told_in_the_morning(stand):
    stand.add()
    stand.now = at(16, 3)
    store.after_restore(stand.conn, stand.now)
    await stand.watching.tick()
    assert stand.sent() == []
    stand.now = at(16, 8, 1)
    await stand.watching.tick()
    assert len(stand.sent()) == 1


def press(stand, chat, label):
    [buttons] = [
        said["reply_markup"]["inline_keyboard"] for _, to, said in stand.sent() if to == chat and "reply_markup" in said
    ]
    labels = [button["text"] for line in buttons for button in line]
    assert labels == ["Watch on", "No need"]
    action = {"Watch on": "on", "No need": "no"}[label]
    return stand.conn.execute(
        "SELECT * FROM button_action WHERE chat_id = ? AND action LIKE ?", (chat, f"%:{action}")
    ).fetchone()


async def test_watch_on_after_a_restore(stand):
    await restored(stand)
    button = press(stand, stand.chats["member"], "Watch on")
    assert not stand.say.pressed(button, "owner")
    assert not stand.say.pressed(button, None)
    stand.conn.execute("UPDATE watch SET until_at = ? WHERE id = 1", (NOW + DAY,))
    assert stand.say.pressed(button, "member")
    for watch in (1, 2, 3):
        row = stand.row(watch)
        assert (row["state"], row["restored_at"], row["next_at"]) == ("on", NOW, NOW)
    assert stand.row(1)["until_at"] == NOW + 30 * DAY
    assert stand.row(2)["until_at"] == NOW + 90 * DAY
    assert stand.row(4)["state"] == "restored"  # the other's own to answer
    assert stand.sent()[-1][2]["text"] == "I watch on."
    assert not stand.say.pressed(button, "member")
    await stand.watching.tick()
    assert len(stand.opened) == 3


async def test_no_need_after_a_restore(stand):
    await restored(stand)
    assert stand.say.pressed(press(stand, stand.chats["member"], "No need"), "member")
    assert [stand.row(watch)["state"] for watch in (1, 2, 3, 4)] == ["stopped"] * 3 + ["restored"]
    assert stand.row(1)["address"] is None
    assert stand.sent()[-1][2]["text"] == "All right, I watch them no more."
    assert not stand.say.pressed(press(stand, stand.chats["member"], "Watch on"), "member")


async def test_watch_on_when_the_links_were_taken_meanwhile_opens_nothing(stand):
    await restored(stand)
    stand.having.clear()
    stand.say.pressed(press(stand, stand.chats["member"], "Watch on"), "member")
    await stand.watching.tick()
    assert stand.opened == []
    assert stand.row(1)["state"] == "ended"
