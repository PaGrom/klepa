"""#1148: what is new after an upgrade, told by Klepa in her own words: the authors' lines, which of them are new here,
the unit of the owner's reader, and the one message that waits three minutes for it."""

import asyncio
import dataclasses
import json
import os
from types import SimpleNamespace

import pytest

from helpers import OWNER, reader_of
from klepa_core import __version__, upgrade_job, whatsnew
from klepa_core.app import acquire_lock
from klepa_core.changelog import Line
from klepa_core.config import HostConfig
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.instruction import news_instruction
from klepa_core.host.tools import ToolRefused
from klepa_core.locale import load_locale
from klepa_core.modules.bundle import read_bundle
from klepa_core.modules.desk import SHIPPED
from klepa_core.modules.store import ModuleStore
from klepa_core.upgrade import LOCK_NAME
from klepa_core.whatsnew import NewsRefused, WhatsNew
from test_pictures import photo
from test_reader import box, worker  # noqa: F401  (fixtures)
from test_tools import NOW, issue, signed

PHOTO = "A photo of a paper that belongs to an older one is put to it."
MAIL = "Mail from 3 mailboxes is read together."
OLD = "What was told long ago stays told."
NEWEST, OLDER, BASE = __version__, "0.3.12", "0.3.7"
AT = NOW - 10


def log_of(*parts):
    """A changelog, the newest first: version, kind, text, what it needs."""
    rows = [f"## [{v}] - 2026-01-01\n\n### {kind}\n- {text}" + (f" <!-- needs: {n} -->" if n else "")
            for v, kind, text, n in parts]  # fmt: skip
    return "# Changelog\n\n" + "\n\n".join(rows) + "\n"


@pytest.fixture
def new(core_db, tmp_path):
    cfg, conn, _ = core_db
    path = tmp_path / "CHANGELOG.md"
    path.write_text(log_of((NEWEST, "Added", MAIL, "mail"), (OLDER, "Added", PHOTO, None), (BASE, "Added", OLD, None)))
    now = [NOW]
    made = WhatsNew(
        conn,
        EventLog(conn),
        "owner",
        lambda module: module == "mail",
        locale=load_locale("en"),
        path=path,
        clock=lambda: now[0],
    )
    made.turns = True
    made.since(BASE)
    return SimpleNamespace(it=made, conn=conn, path=path, now=now, cfg=cfg)


def told(conn):
    return {row[0] for row in conn.execute("SELECT name FROM news_told")}


def state(conn):
    row = conn.execute("SELECT state FROM news_unit").fetchone()
    return None if row is None else row[0]


def running(new):
    assert new.it.words(AT) is None
    new.conn.execute("UPDATE news_unit SET state = 'running'")
    return new.conn.execute("SELECT id FROM news_unit").fetchone()[0]


# ---- what the authors write ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    ["Short.", "x" * 250 + ".", "The caf\u00e9 is kept.", "See example.com for all of it.", "Send /week to her.",
     "The bill is read (#1148) at last.",
     "Call 555 010 00 00 for it.", "No stop at the end of it", "Two\nlines stand here."],
)  # fmt: skip
def test_a_line_that_breaks_the_rules_is_refused(text):
    with pytest.raises(ValueError, match="news"):
        whatsnew.check(Line("0.3.1", "2026-01-01", "Added", text, ()))


# ---- what is new here ------------------------------------------------------------------------------------------------
def test_new_is_what_was_not_told_and_what_the_family_has(new):
    assert [line.text for line in new.it.fresh()] == [MAIL, PHOTO]  # the newest first
    new.it.on = lambda need: False
    assert [line.text for line in new.it.fresh()] == [PHOTO]
    new.conn.execute("INSERT INTO news_told(name, at) VALUES (?, 1)", (OLDER,))
    assert new.it.fresh() == []


def test_a_repair_comes_after_all_else(new):
    new.path.write_text(log_of((NEWEST, "Fixed", MAIL, None), (OLDER, "Changed", PHOTO, None)))
    assert [line.text for line in new.it.fresh()] == [PHOTO, MAIL]


def test_an_upgrade_over_several_versions_tells_of_all_of_them(new):
    """Also on an install whose marks are the numbers of pull requests, as before #1267."""
    new.conn.execute("UPDATE news_told SET name = '1249'")
    assert [line.text for line in new.it.fresh()] == [MAIL]  # from where, nobody knows: this version alone
    new.it.since("0.3.11")
    assert [line.text for line in new.it.fresh()] == [MAIL, PHOTO]
    new.it.since(OLDER)  # the news of the last upgrade never went: they are still new
    assert [line.text for line in new.it.fresh()] == [MAIL, PHOTO]


def test_no_more_than_the_twelve_newest_are_shown(new):
    new.path.write_text(log_of(*((f"0.3.{n}", "Added", f"Line {n} is here.", None) for n in range(50, 20, -1))))
    assert [line.version for line in new.it.fresh()] == [f"0.3.{n}" for n in range(50, 38, -1)]


# ---- the unit --------------------------------------------------------------------------------------------------------
def test_the_turn_gets_the_lines_and_nothing_of_the_family(new):
    unit = running(new)
    text = new.it.turn_text(unit)
    assert f"n1: {MAIL}" in text
    assert f"n2: {PHOTO}" in text
    assert "klepa__write_news" in text
    assert not any(member.name in text for member in new.cfg.members)


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ('When you offer "Writing first" to somebody, she says when.', "module_rounds_button"),
        ("With writing first on, she looks sooner.", "module_rounds_button"),
        ("Writing first can be offered.", "module_rounds_button"),
        ('A button "Check for updates" in the service chat.', "check_updates_button"),
        ('Every alert that says it has the button "Resume".', "resume_button"),
        ("Web search is set up in the chat.", "module_web_search_title"),
    ],
)
@pytest.mark.parametrize("code", ["ru", "sr", "uk"])
def test_a_button_and_a_module_are_named_as_the_family_sees_them(new, code, line, key):
    """#1267: the model translated "Writing first", and nothing in the chat has that name."""
    new.path.write_text(log_of((NEWEST, "Added", line, None)))
    new.it.locale = load_locale(code)
    theirs = new.it.locale.service_text(key)
    text = new.it.turn_text(running(new))
    assert text.count(f'"{theirs}"') == 1
    assert load_locale("en").service_text(key).lower() not in text.lower()


def test_a_module_that_comes_with_klepa_has_its_own_title(new):
    new.path.write_text(log_of((NEWEST, "Added", 'The card of "Mail" says more.', None)))
    new.it.locale = load_locale("sr")
    title = read_bundle(SHIPPED / "mail", forbidden_hosts=()).named("sr").title
    assert title != "Mail"
    assert f'The card of "{title}" says more.' in new.it.turn_text(running(new))


@pytest.mark.parametrize(
    "line",
    [
        "Links and mail open sooner, and the weather too.",  # words, not names
        "A new key works at once.",
        '"Cancel" right after a voice message stops it.',  # what one says: no button of the service chat
    ],
)
def test_all_else_stays_as_the_authors_wrote_it(new, line):
    new.path.write_text(log_of((NEWEST, "Added", line, None)))
    new.it.locale = load_locale("ru")
    assert f"n1: {line}" in new.it.turn_text(running(new))


def test_a_name_that_two_things_share_stays_as_it_is(new):
    line = 'The card "Links" opens sooner.'
    new.path.write_text(log_of((NEWEST, "Added", line, None)))
    ru = load_locale("ru")
    new.it.locale = dataclasses.replace(ru, service={**ru.service, "module_links_title": "another"})
    assert f"n1: {line}" in new.it.turn_text(running(new))


def test_in_english_nothing_is_changed(new):
    line = 'With writing first on, "Writing first" stays.'
    new.path.write_text(log_of((NEWEST, "Added", line, None)))
    new.it.locale = load_locale("en")
    assert f"n1: {line}" in new.it.turn_text(running(new))


def test_names_that_cannot_be_found_cost_the_news_nothing(new, monkeypatch):
    monkeypatch.setattr(whatsnew, "names_in", lambda locale: 1 / 0)
    new.it.locale = load_locale("ru")
    assert f"n1: {MAIL}" in new.it.turn_text(running(new))
    assert new.conn.execute("SELECT count(*) FROM event_log WHERE kind = 'news_names_failed'").fetchone()[0] == 1


def test_what_is_written_is_told(new):
    unit = running(new)
    new.it.write(unit, "Mail of 3 boxes, i.e. all of them, is read together.\nA photo finds its paper.", ["n1", "n2"])
    assert new.it.words(AT).startswith("Mail of 3 boxes")


@pytest.mark.parametrize(
    ("text", "ids", "why"),
    [
        ("Fine.", ["n3"], "n3"),
        ("Fine.", ["n1", "n1"], "each once"),
        ("Fine.", [], "ids"),
        ("", ["n1"], "both"),
        ("x" * 501, ["n1"], "500"),
        ("Mail of 5 boxes.", ["n1"], "“5”"),
        ("Mail of 3 boxes.", ["n2"], "“3”"),
        ("Look:\nexample.com", ["n1"], "example.com"),
        ("Look: exam\u200bple.com", ["n1"], "example.com"),
        ("Write /week now.", ["n1"], "/"),
        ("Ask @somebody.", ["n1"], "@"),
        ("See https://a.b", ["n1"], "https://"),
        ("See www.a", ["n1"], "www."),
        ("Call 3 555 01 00 00.", ["n1"], "3 555 01"),
        ("Look: a\\b.", ["n1"], "\\"),
        ("Look: <b>.", ["n1"], "<"),
        ("One | two.", ["n1"], "|"),
        ("See #one.", ["n1"], "#"),
        ("It costs $USD.", ["n1"], "$USD"),
    ],
)  # fmt: skip
def test_what_was_not_listed_or_leads_away_is_refused(new, text, ids, why):
    unit = running(new)
    with pytest.raises(NewsRefused) as refused:
        new.it.write(unit, text, ids)
    assert why in str(refused.value)
    assert state(new.conn) == "running"


def test_a_unit_that_is_over_takes_no_words(new):
    unit = running(new)
    new.it.write(unit, "", [])
    assert state(new.conn) == "nothing"
    with pytest.raises(NewsRefused, match="over"):
        new.it.write(unit, "Fine.", ["n1"])


# ---- waiting for it --------------------------------------------------------------------------------------------------
def test_it_is_waited_for_three_minutes_and_then_no_turn_is_spent_on_it(new):
    assert new.it.words(AT) is None
    new.now[0] = AT + 179
    assert new.it.words(AT) is None
    new.now[0] = AT + 180
    assert new.it.words(AT) == ""
    assert state(new.conn) == "failed"
    assert told(new.conn) == {BASE}


@pytest.mark.parametrize("ended", ["failed", "cancelled"])
def test_a_turn_that_failed_is_not_waited_for(new, ended):
    running(new)
    new.conn.execute("UPDATE news_unit SET state = ?", (ended,))
    assert new.it.words(AT) == ""


def test_nothing_is_asked_for_without_a_reader_at_a_used_up_limit_or_too_late(new):
    new.it.turns = False
    assert new.it.words(AT) == ""
    new.it.turns, new.it.limited = True, lambda: True
    assert new.it.words(AT) == ""
    new.it.limited = lambda: False
    assert new.it.words(AT - 200) == ""
    assert state(new.conn) is None


# ---- the message -----------------------------------------------------------------------------------------------------
@pytest.fixture
def core(new):
    cfg, conn = new.cfg, new.conn
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    events = EventLog(conn)
    made = upgrade_job.News(cfg, conn, Outbox(conn, None, events, bot="service"), events, clock=lambda: new.now[0])
    made.whatsnew, made.paused = new.it, lambda: False
    return made


def kept(new, key="upgrade_done", at=AT, version=__version__):
    upgrade_job.keep_news(new.cfg, key, {"version": version}, at)


def texts(conn):
    return [json.loads(row[0])["text"] for row in conn.execute("SELECT payload FROM outbound WHERE bot = 'service'")]


def test_one_message_brings_the_word_and_the_news(new, core):
    kept(new)
    assert not core.tell()
    assert texts(new.conn) == []
    new.conn.execute("UPDATE news_unit SET state = 'running'")
    new.it.write(1, "Photos find their paper.", ["n2"])
    assert core.tell()
    done = new.cfg.locale.service_text("upgrade_done", version=__version__)
    assert texts(new.conn) == [f"{done}\n\nPhotos find their paper."]
    assert NEWEST in told(new.conn)
    assert not core.tell()


def test_core_stopped_before_the_file_went_says_it_once(new, core):
    kept(new)
    core.tell()
    new.conn.execute("UPDATE news_unit SET state = 'running'")
    new.it.write(1, "Photos find their paper.", ["n2"])
    assert core.tell()
    before = told(new.conn)
    kept(new)
    assert not core.tell()
    assert not core.path.exists()
    assert len(texts(new.conn)) == 1
    assert told(new.conn) == before


def test_nothing_worth_telling_is_never_offered_again(new, core):
    kept(new)
    core.tell()
    new.conn.execute("UPDATE news_unit SET state = 'running'")
    new.it.write(1, "", [])
    assert core.tell()
    assert texts(new.conn) == [new.cfg.locale.service_text("upgrade_done", version=__version__)]
    assert NEWEST in told(new.conn)


def test_without_words_in_time_the_plain_one_goes_and_the_lines_stay_new(new, core):
    kept(new)
    assert not core.tell()
    new.now[0] = AT + 180
    assert core.tell()
    assert texts(new.conn) == [new.cfg.locale.service_text("upgrade_done", version=__version__)]
    assert len(new.it.fresh()) == 2


def test_news_the_family_has_not_got_are_done_with(new, core):
    new.path.write_text(log_of((NEWEST, "Added", MAIL, "mail"), (BASE, "Added", OLD, None)))
    new.it.on = lambda need: False
    kept(new)
    assert core.tell()
    assert NEWEST in told(new.conn)
    assert state(new.conn) is None


def test_a_paused_klepa_and_another_version_wait_for_nothing(new, core):
    core.paused = lambda: True
    kept(new, "upgrade_done_paused")
    assert core.tell()
    kept(new, version="0.0.1", at=AT + 1)
    assert not core.tell()
    assert not core.path.exists()
    assert state(new.conn) is None


def test_paused_after_the_upgrade_ended_it_waits_for_nothing_either(new, core):
    core.paused = lambda: True
    kept(new)
    assert core.tell()
    assert texts(new.conn) == [new.cfg.locale.service_text("upgrade_done", version=__version__)]
    assert state(new.conn) is None
    assert len(new.it.fresh()) == 2


def test_no_unit_is_begun_while_the_upgrade_still_runs(new, core):
    kept(new)
    held = acquire_lock(new.cfg.data_dir / LOCK_NAME)
    try:
        assert not core.tell()
        assert state(new.conn) is None
    finally:
        os.close(held)


@pytest.mark.parametrize("where", ["words", "done"])
def test_a_fault_in_the_news_costs_the_word_nothing(new, core, monkeypatch, where):
    new.it.turns = False
    monkeypatch.setattr(new.it, where, lambda at: 1 / 0)
    kept(new)
    assert core.tell()
    assert texts(new.conn) == [new.cfg.locale.service_text("upgrade_done", version=__version__)]


# ---- the reader ------------------------------------------------------------------------------------------------------
@pytest.fixture
def nworker(worker, new):  # noqa: F811
    reader = worker[0]
    new.it.clock = worker[2]
    reader.news = new.it
    reader.queue.news_text = new.it.turn_text
    new.at = worker[2]()
    return worker


def test_the_owners_reader_writes_it(nworker, new):
    reader, conn = nworker[0], nworker[1]
    new.it.words(new.at)
    asyncio.run(reader.step())
    assert state(conn) == "running"
    assert reader.current_kind(reader_of("personal:owner")) == "news"
    message = conn.execute("SELECT host_message_id FROM news_unit").fetchone()[0]
    served = reader.queue._message(conn.execute("SELECT * FROM host_message WHERE id = ?", (message,)).fetchone())
    assert PHOTO in served["text"]


async def refuses(message_id):
    """The gateway does not take the unit's job."""
    return False


@pytest.mark.parametrize("how", ["reply", "time", "late", "restart", "refused"])
def test_it_has_one_chance(nworker, new, how):
    reader, conn = nworker[0], nworker[1]
    new.it.words(new.at)
    if how == "refused":
        reader.launch = refuses
    asyncio.run(reader.step())
    if how == "reply":
        reader.on_reply(conn.execute("SELECT host_message_id FROM news_unit").fetchone()[0], ok=True, kind=None)
    elif how == "time":
        reader.tick_running(181)
    elif how == "late":
        new.it.clock = lambda: new.at + 180
        assert new.it.words(new.at) == ""
    elif how == "restart":
        reader.current = None
        reader.recover()
    asyncio.run(reader.step())
    assert state(conn) == "failed"
    assert reader.current is None


def test_it_goes_before_a_reading(nworker, new):
    reader, conn = nworker[0], nworker[1]
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    new.it.words(new.at)
    asyncio.run(reader.step())
    assert reader.current.kind == "news"


def test_a_unit_whose_message_went_costs_no_turn(nworker, new):
    reader, conn = nworker[0], nworker[1]
    new.it.words(new.at)
    conn.execute("UPDATE news_unit SET queued_at = queued_at - 180")
    asyncio.run(reader.step())
    assert state(conn) == "failed"
    assert reader.current is None


def test_without_a_reader_of_the_owners_it_is_cancelled(nworker, new, monkeypatch):
    reader, conn = nworker[0], nworker[1]
    monkeypatch.setattr(reader.queue.peers, "reader_peers", lambda: {})
    new.it.words(new.at)
    asyncio.run(reader.step())
    assert state(conn) == "cancelled"


# ---- the tool --------------------------------------------------------------------------------------------------------
@pytest.fixture
def nbox(box, new):  # noqa: F811
    box.news = new.it
    unit, peer = running(new), reader_of("personal:owner")
    message = box.conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, 1, ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    box.conn.execute("UPDATE news_unit SET host_message_id = ? WHERE id = ?", (message, unit))
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES ('news-1', 'boot', ?, ?, ?, ?, ?, ?)",
        (peer, peer, NOW, message, NOW, NOW + 600),
    )
    return box


def test_the_turn_writes_through_its_tool_and_may_do_nothing_else(nbox):
    with pytest.raises(ToolRefused, match="may only write the news"):
        nbox.call("get", signed("get", {"id": "ev-1"}, "news-1", "c1"))
    with pytest.raises(ToolRefused, match="n9"):
        nbox.call("write_news", signed("write_news", {"text": "x", "ids": ["n9"]}, "news-1", "c2"))
    answer = nbox.call("write_news", signed("write_news", {"text": "Photos find it.", "ids": ["n2"]}, "news-1", "c3"))
    assert answer == {"status": "written"}
    with pytest.raises(ToolRefused, match="over"):
        nbox.call("write_news", signed("write_news", {"text": "Again.", "ids": ["n2"]}, "news-1", "c4"))


def test_no_other_turn_writes_the_news(nbox):
    issue(nbox.conn, OWNER, "talk-1")
    with pytest.raises(ToolRefused, match="only the news' turn"):
        nbox.call("write_news", signed("write_news", {"text": "x", "ids": ["n1"]}, "talk-1", "c1"))


def test_the_instruction_of_the_news():
    from klepa_core.host.instruction import MAX_CHARS, NEWS_TOOLS, news_instruction

    text = news_instruction("ru")
    assert NEWS_TOOLS == ("klepa__write_news",)
    assert "Russian" in text
    assert "klepa__write_news" in text
    assert "informal singular" in text
    assert "keep it, never translate" in text
    assert "a man or a woman" in text  # the informal past tense of ru, uk and sr shows it
    assert text.isascii()
    assert len(text) <= MAX_CHARS


# ---- which modules are on --------------------------------------------------------------------------------------------
def test_what_a_line_needs_is_on_when_somebody_has_it(core_db, tmp_path):
    cfg, conn, _ = core_db
    store = ModuleStore(conn, tmp_path / "modules", tmp_path / "keys")
    assert whatsnew.is_on(store, cfg, "owner")
    assert not any(whatsnew.is_on(store, cfg, need) for need in ("mail", "links", "reactions", "web-search", "odd"))
    store.give_builtin("links", "owner")
    store.give_builtin("rounds", "owner")  # offered, and declined
    conn.execute("INSERT INTO round_pref(person_id, given_at) VALUES ('owner', 1)")
    assert not whatsnew.is_on(store, cfg, "rounds")
    conn.execute("UPDATE round_pref SET on_since = 2")
    assert whatsnew.is_on(store, cfg, "rounds")
    assert whatsnew.is_on(store, cfg, "links")
    assert whatsnew.is_on(store, dataclasses.replace(cfg, searchers=("owner",)), "web-search")
    host = HostConfig(1, (), tmp_path / "socket")
    assert not whatsnew.is_on(store, dataclasses.replace(cfg, host=host), "reactions")
    assert whatsnew.is_on(store, dataclasses.replace(cfg, host=dataclasses.replace(host, reactions=True)), "reactions")


def test_an_install_begins_with_nothing_told_and_its_first_upgrade_says_from_where(new, core):
    new.conn.execute("DELETE FROM news_told")
    for copy in ("0.3.9-20270102T000000Z", "0.3.11-20270103T000000Z", f"{__version__}-20270104T000000Z"):
        (new.cfg.data_dir / f"before-upgrade-{copy}").mkdir()
    core.paused = lambda: True
    kept(new)
    assert core.tell()
    assert told(new.conn) == {"0.3.11"}  # also when the news did not go with this one


def test_an_upgrade_that_does_not_say_from_where_is_told_all_the_same(new, core):
    new.conn.execute("DELETE FROM news_told")
    core.events = Seen()
    kept(new)
    assert not core.tell()  # the words are being written
    assert not core.tell()
    assert core.events.names == ["upgrade_from_unknown"]  # once, not at every look
    new.now[0] = AT + 180
    assert core.tell()
    assert texts(new.conn) == [new.cfg.locale.service_text("upgrade_done", version=__version__)]


class Seen:
    def __init__(self):
        self.names = []

    def log(self, name, data):
        self.names.append(name)


# ---- after a card that told them (#1267) -----------------------------------------------------------------------------
def test_news_that_stood_on_a_fresh_card_are_not_told_twice(new, core):
    new.it.offered(NEWEST)
    new.it.pressed(NEWEST)
    kept(new)
    assert core.tell()
    assert texts(new.conn) == [new.cfg.locale.service_text("upgrade_done", version=__version__)]
    assert NEWEST in told(new.conn)
    assert state(new.conn) is None


def test_a_card_that_nobody_pressed_changes_nothing(new, core):
    """The upgrade came from the Terminal."""
    new.it.offered(NEWEST)
    kept(new)
    assert not core.tell()
    assert state(new.conn) == "queued"


def test_a_card_of_four_days_ago_was_long_ago(new, core):
    new.now[0] = NOW - 4 * 86_400
    new.it.offered(NEWEST)
    new.now[0] = NOW
    new.it.pressed(NEWEST)
    kept(new)
    assert not core.tell()


def test_the_news_of_another_version_on_a_card_are_not_these(new, core):
    new.it.offered("99.0.0")
    new.it.pressed("99.0.0")
    kept(new)
    assert not core.tell()


def test_what_a_card_shows_again_counts_from_the_last_time(new):
    new.now[0] = NOW - 9 * 86_400
    new.it.offered(NEWEST)
    new.now[0] = NOW
    new.it.offered(NEWEST)
    new.it.pressed(NEWEST)
    assert new.it.words(AT) == ""


def test_the_marks_of_a_card_are_no_version_that_was_told(new):
    new.it.offered("99.0.0")
    new.it.pressed("99.0.0")
    assert [line.text for line in new.it.fresh()] == [MAIL, PHOTO]


def test_a_unit_of_an_earlier_run_is_ended_at_the_start(new):
    assert new.it.words(AT) is None
    new.it.begin()
    assert state(new.conn) == "failed"
    assert new.it.words(AT) == ""


def test_only_the_turn_of_a_card_is_one(new):
    def turn(unit, message):
        new.conn.execute("UPDATE news_unit SET host_message_id = ? WHERE id = ?", (message, unit))
        return new.it.is_card(message)

    new.it.words(AT)
    new.it.for_card(AT + 1, new.it.fresh())
    after, card = (row[0] for row in new.conn.execute("SELECT id FROM news_unit ORDER BY kept_at").fetchall())
    assert (turn(after, 7), turn(card, 8), new.it.is_card(9), new.it.is_card(None)) == (False, True, False, False)


def test_the_turn_for_a_card_knows_that_the_version_is_not_here_yet(new):
    after = news_instruction("ru")
    assert "was just upgraded" in after
    out = news_instruction("ru", out=True)
    assert "was just upgraded" not in out
    assert "not installed yet" in out
    assert out.partition("The message lists")[2] == after.partition("The message lists")[2].replace(
        "what they can do or see now", "what they will be able to do or see with it"
    ).replace("no word of the upgrade itself", "no word of the version or of installing it")
