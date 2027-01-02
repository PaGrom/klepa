"""`klepa_news` (#1267): "what is new?" at any time, answered from the changelog that ships, to each person what is for
them: the lines of the days they ask about, and of what is off for them nothing but to the owner."""

import json
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER
from hub_stand import Stand
from klepa_core import __version__
from klepa_core.events import EventLog
from klepa_core.host.tools import Outside, ToolRefused
from klepa_core.locale import load_locale
from klepa_core.modules import desk as desk_module
from klepa_core.modules.budget import modules_part, person_cost
from klepa_core.modules.builtin import NEWS, builtin_lines
from klepa_core.modules.bundle import BundleRefused, read_bundle
from klepa_core.modules.hub import RESULT_CHARS
from klepa_core.newsdesk import AGAIN, ALL, LINES, NEW_LINES, PICK, TELL, NewsDesk, has
from klepa_core.releases import newer
from modules_kit import write_bundle

NOW = datetime(2026, 6, 30, 23, 30, tzinfo=UTC).timestamp()
PAPER = "A photo of a paper is put to the one it belongs to."
ROUNDS = "Klepa can write first. It is off until you turn it on."
SEEN = "Klepa sees the reactions under her messages."
MAIL = "Mail from three mailboxes is read together."
OLD = "A reminder can come once."
LINE = "klepa_news(days: number): What is new in Klepa. A month is 30."


def log_of(*parts):
    """A changelog, the newest first: version, day, kind, text, what it needs."""
    return "\n\n".join(
        f"## [{version}] - {day}\n\n### {kind}\n- {text}" + (f" <!-- needs: {needs} -->" if needs else "")
        for version, day, kind, text, needs in parts
    )


@pytest.fixture
def news(tmp_path):
    """Who has what is in `having`."""
    path, having, now, waits = tmp_path / "CHANGELOG.md", set(), [NOW], [None]
    path.write_text(log_of(("0.3.9", "2026-06-30", "Added", PAPER, None)))
    logged, here = [], threading.get_ident()

    def log(kind, fields):
        assert threading.get_ident() == here  # the log is in the database, which is this thread's alone
        logged.append((kind, fields))

    it = NewsDesk(
        SimpleNamespace(log=log),
        "owner",
        lambda person, need: (person, need) in having,
        locale=load_locale("en"),
        zone=UTC,
        offer=lambda: waits[0],
        card=lambda: True,
        path=path,
        version="0.3.10",
        clock=lambda: now[0],
    )
    return SimpleNamespace(it=it, path=path, having=having, now=now, waits=waits, logged=logged)


async def told(news, days=30, person="member"):
    return (await news.it.ask(person, 7, 5, "run-1", {"days": days})).text


def rows(text):
    return [row.removeprefix("- ") for row in text.splitlines() if row.startswith("- ")]


# ---- which lines -----------------------------------------------------------------------------------------------------
async def test_the_lines_of_those_days_stand_by_version_and_day_with_how_to_tell_them(news):
    news.path.write_text(
        log_of(
            ("0.3.9", "2026-06-30", "Fixed", MAIL, None),
            ("0.3.8", "2026-06-29", "Added", PAPER, None),
            ("0.3.7", "2026-06-28", "Added", OLD, None),
        )
    )
    text = await told(news, 1)
    assert f"0.3.9, 2026-06-30\n- {MAIL}\n\n0.3.8, 2026-06-29\n- {PAPER}" in text
    assert OLD not in text
    assert text.startswith(TELL)
    assert OLD in await told(news, 2)


async def test_a_day_is_the_familys(news):
    news.path.write_text(log_of(("0.3.9", "2026-06-29", "Added", PAPER, None)))
    assert "Nothing new" not in await told(news, 1)
    news.it.zone = ZoneInfo("Pacific/Auckland")  # there it is July already
    assert "Nothing new" in await told(news, 1)


async def test_a_repair_stands_last_in_its_version(news):
    both = f"## [0.3.9] - 2026-06-30\n\n### Fixed\n- {MAIL}\n\n### Changed\n- {PAPER}\n"
    news.path.write_text(both)
    assert rows(await told(news)) == [PAPER, MAIL]


async def test_a_version_that_is_not_installed_is_no_news_yet(news):
    news.path.write_text(
        log_of(("0.3.11", "2026-06-30", "Added", MAIL, None), ("0.3.10", "2026-06-30", "Added", PAPER, None))
    )
    assert rows(await told(news)) == [PAPER]


def many(kind, first, last, day="2026-06-30"):
    return [(f"0.2.{n}", day, kind, f"{kind} {n} is here.", None) for n in range(first, last, -1)]


async def test_repairs_of_last_week_push_out_nothing_new_of_the_month(news):
    """A month has over a hundred lines, most of them repairs: cut by age alone it was the last eight days."""
    news.path.write_text(
        log_of(*many("Fixed", 200, 140), *many("Added", 140, 110, "2026-06-10"), *many("Fixed", 110, 90, "2026-06-09"))
    )
    found = rows(await told(news))
    assert found == [f"Fixed {n} is here." for n in range(200, 190, -1)] + [
        f"Added {n} is here." for n in range(140, 110, -1)
    ]
    assert len(found) == LINES
    assert "Not shown here: 70 repairs of those days. A few days alone show more repairs." in await told(news)


async def test_what_is_new_is_cut_only_when_there_is_very_much_of_it(news):
    news.path.write_text(log_of(*many("Changed", 130, 0), *many("Security", 0, -1)))
    text = await told(news)
    assert rows(text) == [f"Changed {n} is here." for n in range(130, 130 - NEW_LINES, -1)]
    assert (
        "Not shown here: 1 repair and 30 older things of those days. A few days alone show more repairs. "
        "The older things cannot be had here: fewer days do not show them."
    ) in text


async def test_long_lines_are_cut_before_the_answer_becomes_a_file(news):
    """OpenClaw puts a longer one into a file, and the model is given its name instead of the news."""
    long = [
        (v, day, kind, f"{text} {'x' * (249 - len(text))}", need) for v, day, kind, text, need in many("Added", 100, 0)
    ]
    news.path.write_text(log_of(*long))
    text = await told(news)
    found = rows(text)
    assert 30 < len(found) < NEW_LINES
    assert len(text) <= RESULT_CHARS
    assert found[0].startswith("Added 100 is here.")
    assert f"Not shown here: {100 - len(found)} older things of those days. The older things cannot be had" in text


async def test_all_is_shown_when_it_is_not_much(news):
    assert "Not shown" not in await told(news)


async def test_only_who_got_more_than_a_few_is_to_be_offered_the_rest(news):
    few = await told(news)
    assert few.startswith(f"{TELL} {ALL}\n\n")
    assert AGAIN not in few
    news.path.write_text(log_of(*many("Added", 5, 0)))
    many_of_them = await told(news)
    assert many_of_them.startswith(f"{TELL} {PICK}\n\n")
    assert many_of_them.endswith(f"\n\n{AGAIN}")  # with forty lines between, the first words alone are not kept to


async def test_with_nothing_in_those_days_the_newest_that_is_for_them_is_told(news):
    news.path.write_text(
        log_of(
            ("0.3.9", "2026-06-30", "Added", MAIL, "mail"),
            ("0.3.8", "2026-03-02", "Added", PAPER, None),
            ("0.3.7", "2026-03-01", "Added", OLD, None),
        )
    )
    text = await told(news, 7)
    assert "Nothing new for them in the last 7 days" in text
    assert "0.3.8, 2026-03-02" in text
    assert rows(text) == [PAPER]


async def test_with_nothing_at_all_for_them_it_says_so(news):
    news.path.write_text(log_of(("0.3.9", "2026-06-30", "Added", MAIL, "mail")))
    text = await told(news)
    assert "Nothing new for them" in text
    assert rows(text) == []


@pytest.mark.parametrize("days", [0, -1, 367])
async def test_days_are_from_one_to_a_year(news, days):
    with pytest.raises(ToolRefused, match="1 to 366") as refusal:
        await told(news, days)
    assert refusal.value.reason == "news days"


@pytest.mark.parametrize("broken", [b"\xff\xfe", None])
async def test_a_changelog_that_cannot_be_read_is_said(news, broken):
    news.path.unlink() if broken is None else news.path.write_bytes(broken)
    assert "cannot tell" in await told(news)
    assert news.logged[0][0] == "news_unread"


# ---- for whom --------------------------------------------------------------------------------------------------------
async def test_a_member_hears_nothing_of_what_is_off_for_them(news):
    news.path.write_text(
        log_of(
            ("0.3.9", "2026-06-30", "Added", ROUNDS, "owner or rounds"),
            ("0.3.8", "2026-06-30", "Changed", MAIL, "mail"),
            ("0.3.7", "2026-06-30", "Changed", "The owner is told of a full disk.", "owner"),
            ("0.3.6", "2026-06-30", "Added", PAPER, None),
        )
    )
    news.having |= {("owner", "rounds"), ("owner", "mail")}
    text = await told(news)
    assert rows(text) == [PAPER]
    assert "off for them" not in text
    news.having |= {("member", "rounds"), ("member", "mail")}
    assert rows(await told(news)) == [f"{ROUNDS} (on for them)", f"{MAIL} (on for them)", PAPER]


@pytest.mark.parametrize(
    ("need", "card"),
    [("rounds", "rounds"), ("links", "links"), ("web-search", "search"), ("mail", "all"), ("weather", "all")],
)
async def test_the_owner_hears_that_it_is_off_for_them_and_which_card_turns_it_on(news, need, card):
    news.path.write_text(log_of(("0.3.9", "2026-06-30", "Added", ROUNDS, f"owner or {need}")))
    news.having.add(("member", need))
    assert rows(await told(news, person="owner")) == [
        f"{ROUNDS} (off for them; modules_card {card} sends the card for it)"
    ]
    news.it.card = lambda: False
    assert rows(await told(news, person="owner")) == [f"{ROUNDS} (off for them)"]
    news.having.add(("owner", need))
    assert rows(await told(news, person="owner")) == [f"{ROUNDS} (on for them)"]


async def test_reactions_have_no_card(news):
    news.path.write_text(log_of(("0.3.9", "2026-06-30", "Added", SEEN, "owner or reactions")))
    assert rows(await told(news, person="owner")) == [f"{SEEN} (off for them)"]


async def test_what_needs_two_things_is_for_who_has_both(news):
    news.path.write_text(log_of(("0.3.9", "2026-06-30", "Added", SEEN, "reactions, rounds")))
    news.having.add(("member", "reactions"))
    assert rows(await told(news)) == []
    news.having.add(("member", "rounds"))
    assert rows(await told(news)) == [f"{SEEN} (on for them)"]


async def test_the_owner_alone_hears_of_a_version_whose_card_waits(news):
    assert "0.3.11" not in await told(news, person="owner")
    news.waits[0] = "0.3.11"
    text = await told(news, person="owner")
    assert "0.3.11" in text
    assert "service chat" in text
    assert "0.3.11" not in await told(news)
    news.path.write_text("")
    assert "0.3.11" in await told(news, person="owner")


# ---- the names of the chat -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("code", ["ru", "sr", "uk"])
async def test_a_button_and_a_module_are_named_as_the_family_sees_them(news, code):
    news.path.write_text(log_of(("0.3.9", "2026-06-30", "Added", 'A button "Check for updates" is there.', None)))
    news.it.locale = load_locale(code)
    [row] = rows(await told(news))
    assert f'"{news.it.locale.service_text("check_updates_button")}"' in row


async def test_when_the_names_cannot_be_read_the_lines_go_as_written(news, monkeypatch):
    def broken(locale):
        raise KeyError("x")

    monkeypatch.setattr("klepa_core.newsdesk.names_in", broken)
    news.it.locale = load_locale("ru")
    assert rows(await told(news)) == [PAPER]
    assert news.logged == [("news_names_failed", {"error": "KeyError"})]


# ---- who has what ----------------------------------------------------------------------------------------------------
def test_who_has_what_is_read_from_the_database_and_the_config(core_db, tmp_path):
    _, conn, _ = core_db
    store = Stand(conn, tmp_path).store

    def theirs(person, *, searchers=(), reactions=False):
        needs = ("rounds", "links", "web-search", "reactions", "mail", "nobody-knows")
        return {need for need in needs if has(store, person, need, searchers=searchers, reactions=reactions)}

    assert theirs("member") == set()
    store.give_builtin("links", "member")
    store.give_builtin("rounds", "member")  # offered, and not taken yet
    conn.execute("INSERT INTO round_pref(person_id, given_at) VALUES ('member', 1)")
    assert theirs("member") == {"links"}
    conn.execute("UPDATE round_pref SET on_since = 1")
    assert theirs("member", searchers={"owner"}, reactions=True) == {"links", "rounds", "reactions"}
    assert theirs("member", searchers={"member"}) == {"links", "rounds", "web-search"}
    assert theirs("owner") == set()


def test_who_has_a_module(core_db, tmp_path):
    stand = Stand(core_db[1], tmp_path)
    stand.install("member")
    assert has(stand.store, "member", "demo", searchers=(), reactions=False)
    assert not has(stand.store, "owner", "demo", searchers=(), reactions=False)


# ---- an entry of Core's own ------------------------------------------------------------------------------------------
@pytest.fixture
def stand(core_db, tmp_path, news):
    stand = Stand(core_db[1], tmp_path)
    stand.hub.builtins["klepa_news"] = news.it.ask
    return stand


def test_everybody_has_it_without_being_given_it(stand):
    for person in ("owner", "member"):
        assert stand.hub.part(person) == modules_part([], own=[LINE])
    stand.install("member")
    assert stand.hub.part("member").endswith(f"\n{LINE}")


def test_it_is_there_only_where_something_answers_and_the_modules_work(stand, core_db, tmp_path):
    stand.hub.builtins.clear()
    assert stand.hub.part("member") == ""
    shut = Stand(core_db[1], tmp_path / "shut", sandboxed=False)
    shut.hub.builtins["klepa_news"] = lambda *call: None
    assert shut.hub.part("member") == ""


async def test_a_call_through_klepa_module_brings_the_lines_as_cores_own(stand):
    got = await stand.hub.call("member", "run-1", "klepa_news", json.dumps({"days": 7}), chat_id=MEMBER, row_id=5)
    assert isinstance(got, Outside)
    assert f"0.3.9, 2026-06-30\n- {PAPER}" in got.text
    assert "Text from outside" not in got.text
    assert stand.store.run_bytes("run-1") == 0
    [row] = stand.conn.execute("SELECT module_id, tool, args, outcome FROM module_call").fetchall()
    assert tuple(row) == ("klepa", "news", '{"days":7}', "ok")


def test_a_module_cannot_take_its_name(tmp_path):
    folder = write_bundle(tmp_path / "klepa", change=[('id = "demo"', 'id = "klepa"')])
    with pytest.raises(BundleRefused, match="klepa"):
        read_bundle(folder, forbidden_hosts=())


def test_the_desk_counts_its_line_for_everybody(stand, monkeypatch):
    one = desk_module.ModuleDesk.__new__(desk_module.ModuleDesk)  # its budget alone: the rest needs a bot
    one.store, one.searchers, one._by_word = stand.store, (), None
    cost = person_cost(search=False, modules=stand.hub.part("member"))
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", cost)
    assert one._over([], ["member", "owner"]) == {}
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", cost - 1)
    assert one._over([], ["member", "owner"]) == {"member": 1, "owner": 1}


def test_the_line_is_as_short_as_was_measured():
    [line] = builtin_lines(NEWS)
    assert line == LINE
    assert len(line.encode()) + 1 <= 63  # as the sentence of the links that made room for it


def test_the_shipped_changelog_has_something_for_a_member_without_anything(core_db):
    it = NewsDesk(EventLog(core_db[1]), "owner", lambda person, need: False, locale=load_locale("en"), zone=UTC)
    lines = it.theirs("member")
    assert not newer(lines[0].version, __version__)
    assert len(lines) > 20
