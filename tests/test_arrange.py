"""#412: photos of one document in the old Klepa's archive become its PDF, as a batch's photos do in a chat.

The importer groups the photos one person sent within a minute; once they are read, a background turn of the space's
reader looks at their texts and calls make_pdf once per document among them (a group may hold several documents, or
none). Core makes each PDF as it does a draft's, keeps it in the archive, and sends it to nobody."""

import asyncio
import json

import pytest

from helpers import OWNER, reader_of
from klepa_core.host import arrange
from klepa_core.host.tools import ToolRefused
from test_drafts import (
    d,  # noqa: F401 (the drafts' fixture)
    image,
)
from test_reader import Alerts, Gate, Resets, launched, saved, states  # noqa: F401
from test_tools import signed

NOW = 1_800_000_000.0


def vault_photo(
    conn, record_id, at, *, person="owner", space="shared", name=None, text=None, kind="photo", mime="image/jpeg"
):
    """A photo the importer brought over from the old Klepa's archive, sent at `at` (seconds)."""
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, "
        "tags) VALUES (?, ?, ?, ?, ?, ?, ?, 3, ?, 't', ?, 'vault', 0, 0, 0, ?, ?, 'processed', '[]')",
        (record_id, space, kind, name or f"{record_id}.jpg", record_id, f"2026/10/{record_id}.jpg", mime, "a" * 64, at,
         person, f"vault:{record_id}"),
    )  # fmt: skip
    if text is not None:
        conn.execute(
            "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, 'model', 1)",
            (record_id, text),
        )


def groups(conn):
    found = []
    for group in conn.execute("SELECT * FROM import_group ORDER BY id").fetchall():
        pages = conn.execute(
            "SELECT evidence_id FROM import_group_page WHERE group_id = ? ORDER BY position", (group["id"],)
        )
        found.append((group["space_id"], group["person_id"], group["state"], tuple(row[0] for row in pages)))
    return found


@pytest.fixture
def conn(core_db):
    return core_db[1]


# ---- grouping -------------------------------------------------------------------------------------------------------
def test_photos_one_person_sent_within_a_minute_are_one_group_in_the_order_sent(conn):
    vault_photo(conn, "b", 1000, name="report, page 2.jpg")
    vault_photo(conn, "a", 1000, name="report, page 1.jpg")  # the same second: by name
    vault_photo(conn, "c", 1050)
    vault_photo(conn, "far", 1200)  # alone: more than a minute after the last
    assert arrange.group(conn, lambda: NOW) == 1
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b", "c"))]


def test_another_sender_or_space_and_chat_photos_make_no_group_with_them(conn):
    from helpers import record

    vault_photo(conn, "o1", 1000)
    vault_photo(conn, "m1", 1001, person="member")
    vault_photo(conn, "p1", 1002, space="personal:owner")
    record(conn, "t1", chat_id=OWNER, message_id=5, kind="photo", name="t.jpg")  # sent in a chat: its batch drafts it
    conn.execute("UPDATE evidence SET message_date = 1003 WHERE id = 't1'")
    vault_photo(conn, "o2", 1010)
    vault_photo(conn, "doc", 1011, kind="file", name="doc.pdf", mime="application/pdf")  # a PDF is no page
    assert arrange.group(conn, lambda: NOW) == 1
    assert groups(conn) == [("shared", "owner", "queued", ("o1", "o2"))]


def test_grouping_again_makes_nothing_twice(conn):
    vault_photo(conn, "a", 1000)
    vault_photo(conn, "b", 1001)
    assert arrange.group(conn, lambda: NOW) == 1
    vault_photo(conn, "alone", 2000)
    assert arrange.group(conn, lambda: NOW) == 0
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b"))]


# ---- #420: pages imported later join their document -----------------------------------------------------------------
def made_pdf(conn, *photos, state="done"):
    """A draft of a group's turn, made of these photos."""
    draft = conn.execute(
        "INSERT INTO draft(chat_id, person_id, state, revision, created_at, updated_at, imported) "
        "VALUES (1, 'owner', ?, 1, 1, 1, 1)",
        (state,),
    ).lastrowid
    conn.executemany(
        "INSERT INTO draft_page(draft_id, revision, position, evidence_id) VALUES (?, 1, ?, ?)",
        [(draft, n, photo) for n, photo in enumerate(photos)],
    )


def core_pdf(conn, record_id, *photos):
    """A PDF Core made of these photos, with no draft of it (it came back from its card)."""
    vault_photo(conn, record_id, 5000, kind="file", mime="application/pdf")
    conn.execute(
        "UPDATE evidence SET channel = 'core', derived_from = ? WHERE id = ?", (json.dumps(list(photos)), record_id)
    )


@pytest.mark.parametrize("state", ["queued", "running", "done", "failed", "cancelled"])
def test_a_page_imported_later_joins_a_group_that_made_no_document(conn, state):
    vault_photo(conn, "a", 1000)
    vault_photo(conn, "c", 1050)
    arrange.group(conn, lambda: NOW)
    message = conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('reading', 1, 1, 1, 1, 1)"
    ).lastrowid
    conn.execute("UPDATE import_group SET state = ?, host_message_id = ?", (state, message))
    made_pdf(conn, "a", "c", state="failed")  # it could not be drawn: no document
    vault_photo(conn, "b", 1020)  # its file was broken at the first import
    assert arrange.group(conn, lambda: NOW) == 1
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b", "c"))]
    assert conn.execute("SELECT answered_at FROM host_message").fetchone()[0] is not None
    assert arrange.group(conn, lambda: NOW) == 0


def test_pages_imported_later_around_two_groups_make_one(conn):
    for record_id, at in (("a", 1000), ("b", 1010), ("d", 1120), ("e", 1130)):
        vault_photo(conn, record_id, at)
    assert arrange.group(conn, lambda: NOW) == 2
    vault_photo(conn, "c", 1065)
    vault_photo(conn, "f", 1190)  # near the second group only
    assert arrange.group(conn, lambda: NOW) == 1
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b", "c", "d", "e", "f"))]


@pytest.mark.parametrize("how", ["draft", "restored"])
def test_a_group_whose_document_is_made_stays_and_a_late_page_makes_no_other(conn, how):
    vault_photo(conn, "a", 1000)
    vault_photo(conn, "b", 1001)
    arrange.group(conn, lambda: NOW)
    conn.execute("UPDATE import_group SET state = 'done'")
    if how == "draft":
        made_pdf(conn, "a", "b")
    else:
        core_pdf(conn, "pdf", "a", "b")
    vault_photo(conn, "c", 1002)
    vault_photo(conn, "d", 1003)
    assert arrange.group(conn, lambda: NOW) == 0
    assert groups(conn) == [("shared", "owner", "done", ("a", "b"))]


def test_a_late_page_of_another_person_or_space_joins_nothing(conn):
    vault_photo(conn, "a", 1000)
    vault_photo(conn, "b", 1001)
    arrange.group(conn, lambda: NOW)
    vault_photo(conn, "m", 1002, person="member")
    vault_photo(conn, "p", 1002, space="personal:owner")
    assert arrange.group(conn, lambda: NOW) == 0
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b"))]


def test_a_photo_a_restore_brought_back_with_no_date_is_grouped_by_when_it_came(conn):
    vault_photo(conn, "a", None)
    vault_photo(conn, "b", None)
    conn.execute("UPDATE evidence SET received_at = '2024-05-01T10:00:0' || (id = 'b') || '.500+00:00'")
    assert arrange.group(conn, lambda: NOW) == 1
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b"))]
    assert conn.execute("SELECT message_date FROM evidence WHERE id = 'b'").fetchone()[0] == 1714557601


@pytest.mark.parametrize("sent", [5, 50_002])  # the chat's record is far older, or as new as another group
@pytest.mark.parametrize("merged", ["a", "b"])
def test_a_page_merged_into_a_chats_record_keeps_its_place_when_its_group_is_made_anew(conn, merged, sent):
    vault_photo(conn, "a", 1000)
    vault_photo(conn, "b", 1001)
    for n in (20_000, 50_000):  # other groups: never drawn in
        vault_photo(conn, f"x{n}", n)
        vault_photo(conn, f"y{n}", n + 1)
    arrange.group(conn, lambda: NOW)
    conn.execute(
        "UPDATE evidence SET channel = 'telegram', authenticated_subject = 'member', message_date = ? WHERE id = ?",
        (sent, merged),
    )
    vault_photo(conn, "late", 1002)
    assert arrange.group(conn, lambda: NOW) == 1
    assert [group[3] for group in groups(conn)] == [("x20000", "y20000"), ("x50000", "y50000"), ("a", "b", "late")]
    vault_photo(conn, "later", 1003)
    assert arrange.group(conn, lambda: NOW) == 1
    assert groups(conn)[-1][3] == ("a", "b", "late", "later")


def test_an_import_does_not_look_through_the_archive_for_each_photo(conn):
    for n in range(40):  # twenty groups of two, and forty photos alone
        vault_photo(conn, f"g{n}", 100_000 + (n // 2) * 1000 + n % 2)
        vault_photo(conn, f"alone{n}", 900_000 + n * 1000)
    assert arrange.group(conn, lambda: NOW) == 20
    asked: list[str] = []
    conn.set_trace_callback(asked.append)
    assert arrange.group(conn, lambda: NOW) == 0
    conn.set_trace_callback(None)
    assert len(asked) < 10


def test_the_odd_photo_of_a_long_run_does_not_arrange_it_again_at_every_import(conn, monkeypatch):
    monkeypatch.setattr(arrange, "MAX_PAGES", 3)
    for n in range(7):
        vault_photo(conn, f"p{n}", 1000 + n)
    assert arrange.group(conn, lambda: NOW) == 2
    conn.execute("UPDATE import_group SET state = 'done'")
    assert arrange.group(conn, lambda: NOW) == 0
    assert [state for _, _, state, _ in groups(conn)] == ["done", "done"]
    vault_photo(conn, "p7", 1007)
    assert arrange.group(conn, lambda: NOW) == 3
    assert sorted(page for *_, pages in groups(conn) for page in pages) == [f"p{n}" for n in range(8)]


# ---- #422: photos that changed space since they were grouped --------------------------------------------------------
@pytest.mark.parametrize(
    ("moved", "issued", "group"),
    [
        (("a", "b", "c"), "personal:owner", ("personal:owner", "owner", "running", ("a", "b", "c"))),
        (("b",), "shared", ("shared", "owner", "running", ("a", "c"))),
        (("a", "b"), "personal:owner", ("personal:owner", "owner", "running", ("a", "b"))),
    ],
)
def test_a_group_is_arranged_in_the_space_its_photos_are_in(worker, moved, issued, group):
    reader, conn, _ = worker
    for n, record_id in enumerate("abc"):
        vault_photo(conn, record_id, 1000 + n, text=record_id)
    arrange.group(conn, lambda: NOW)
    conn.executemany("UPDATE evidence SET space_id = 'personal:owner' WHERE id = ?", [(r,) for r in moved])
    asyncio.run(reader.step())
    assert groups(conn) == [group]
    arranging = [s for s in ("shared", "personal:owner") if reader.current_kind(reader_of(s)) == "arrange"]
    assert arranging == [issued]


def test_a_group_with_no_two_photos_in_one_space_is_over(worker):
    reader, conn, _ = worker
    for n, record_id in enumerate("ab"):
        vault_photo(conn, record_id, 1000 + n, text=record_id)
    arrange.group(conn, lambda: NOW)
    conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'b'")
    asyncio.run(reader.step())
    reader.recover()  # it stays so
    assert groups(conn) == [("shared", "owner", "cancelled", ("a", "b"))]
    assert reader.current_kind(reader_of("shared")) != "arrange"


def test_a_group_whose_every_page_was_merged_away_is_over(worker):
    reader, conn, _ = worker
    vault_photo(conn, "a", 1000, text="a")
    vault_photo(conn, "b", 1001, text="b")
    arrange.group(conn, lambda: NOW)
    conn.execute("DELETE FROM import_group_page")
    asyncio.run(reader.step())
    assert groups(conn) == [("shared", "owner", "cancelled", ())]


# ---- readiness and the turn's text ----------------------------------------------------------------------------------
def test_a_group_is_ready_once_its_photos_are_read(conn):
    vault_photo(conn, "a", 1000, text="page one")
    vault_photo(conn, "b", 1001)
    conn.execute("INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES ('b', 1, 'shared', "
                 "'queued', 1)")  # fmt: skip
    arrange.group(conn, lambda: NOW)
    assert arrange.next_ready(conn, NOW) is None
    conn.execute("UPDATE reading SET state = 'done'")
    assert arrange.next_ready(conn, NOW)["space_id"] == "shared"


def test_the_turn_is_told_each_photo_with_its_record_name_and_text(conn):
    vault_photo(conn, "a", 1000, name="report 1.jpg", text="Findings: " + "x" * 5000)
    vault_photo(conn, "b", 1001, name="report 2.jpg", text="Signed, the doctor")
    arrange.group(conn, lambda: NOW)
    group_id = conn.execute("SELECT id FROM import_group").fetchone()[0]
    text = arrange.arrange_text(conn, group_id)
    assert all(part in text for part in ("record a", "report 1.jpg", "Findings: ", "record b", "Signed, the doctor"))
    assert len(text) < 2 * arrange.PAGE_CHARS + 1000  # a long page is cut short: the turn decides, it reads no book


# ---- what the turn may do -------------------------------------------------------------------------------------------
@pytest.fixture
def turn(d):  # noqa: F811
    """The drafts' fixture with a ToolBox, and an arrange turn of the shared reader over photos a, b, c and d."""
    from klepa_core.host.tools import ToolBox
    from test_tools import KEY

    persons = {member.telegram_id: member.person_id for member in d.cfg.members}
    names = {member.person_id: member.name for member in d.cfg.members}
    box = ToolBox(d.conn, KEY, persons, names, d.outbox, d.cfg.incoming_dir, clock=d.clock)
    box.readers = {reader_of("shared"): "shared"}
    box.drafts = d.drafts
    for number, content in enumerate((b"one", b"two", b"three", b"four")):
        record_id = "abcd"[number]
        image(d, record_id, content, text=f"text {content.decode()}")
        d.conn.execute("UPDATE evidence SET channel = 'vault', chat_id = 0, message_date = ? WHERE id = ?",
                       (1000 + number, record_id))  # fmt: skip
    vault_photo(d.conn, "other", 5000)
    arrange.group(d.conn, d.clock)
    group_id = d.conn.execute("SELECT id FROM import_group").fetchone()[0]
    peer = reader_of("shared")
    message = d.conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, 1, ?, 1, ?)",
        (peer, peer, d.clock()),
    ).lastrowid
    d.conn.execute("UPDATE import_group SET state = 'running', host_message_id = ? WHERE id = ?", (message, group_id))
    d.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES ('arr-1', 'boot', ?, ?, ?, ?, ?, ?)",
        (peer, peer, d.clock(), message, d.clock(), d.clock() + 600),
    )
    d.box = box
    return d


def test_a_turn_whose_group_went_back_to_the_queue_is_told_it_is_over(turn):
    """#423: not that a summary is."""
    turn.conn.execute("UPDATE import_group SET state = 'queued', host_message_id = NULL")
    with pytest.raises(ToolRefused, match="this background turn is over"):
        make_pdf(turn, {"add": ["a", "b"]})


def make_pdf(turn, params, call="c1"):
    return turn.box.call("make_pdf", signed("make_pdf", params, "arr-1", call))


async def test_the_turn_makes_one_pdf_per_document_and_nobody_is_sent_it(turn):
    first = make_pdf(turn, {"add": ["b", "a"], "title": "Report"})
    second = make_pdf(turn, {"add": ["c", "d"], "title": "Act"}, call="c2")
    assert (first["records"], second["records"]) == (["b", "a"], ["c", "d"])
    await turn.drafts.run_once()
    built = turn.conn.execute(
        "SELECT e.derived_from, e.space_id, e.channel FROM document_version v JOIN evidence e ON e.id = v.evidence_id "
        "ORDER BY v.draft_id"
    ).fetchall()
    assert [(json.loads(row[0]), row[1], row[2]) for row in built] == [
        (["b", "a"], "shared", "core"),
        (["c", "d"], "shared", "core"),
    ]
    assert turn.conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0  # kept, never sent
    assert {row[0] for row in turn.conn.execute("SELECT state FROM draft")} == {"done"}


@pytest.mark.parametrize(
    ("params", "refusal"),
    [
        ({"add": ["a", "other"]}, "this group"),
        ({"add": ["a"]}, "two"),
        ({"draft": 1, "order": [1, 2]}, "add"),
        ({"add": ["a", "b"], "not_a_document": True}, "add"),
    ],
)
def test_the_turn_may_only_make_new_documents_of_its_own_photos(turn, params, refusal):
    with pytest.raises(ToolRefused, match=refusal):
        make_pdf(turn, params)


def test_a_photo_goes_into_one_document_only(turn):
    make_pdf(turn, {"add": ["a", "b"]})
    with pytest.raises(ToolRefused, match="already"):
        make_pdf(turn, {"add": ["b", "c"]}, call="c2")


@pytest.mark.parametrize(
    ("tool", "params"), [("search", {"query": "x"}), ("get", {"id": "a"}), ("view_page", {"id": "other"})]
)
def test_the_turn_may_do_nothing_else(turn, tool, params):
    with pytest.raises(ToolRefused, match="arrange"):  # refused before any tool runs
        turn.box.call(tool, signed(tool, params, "arr-1", "c1"))


# ---- the reader's loop ----------------------------------------------------------------------------------------------
@pytest.fixture
def worker(core_db):
    from helpers import Clock, host_peers
    from klepa_core.events import EventLog
    from klepa_core.host.queue import HostQueue
    from klepa_core.host.reader import Reader

    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    reader = Reader(
        conn, queue, Gate(), Resets(), launched, EventLog(conn), alerts=Alerts(), album_quiet=60.0, clock=clock
    )
    return reader, conn, queue


def test_a_group_is_arranged_after_its_readings_and_before_extractions(worker):
    reader, conn, queue = worker
    vault_photo(conn, "a", 1000, text="page one")
    vault_photo(conn, "b", 1001, text="page two")
    arrange.group(conn, lambda: NOW)
    asyncio.run(reader.step())
    assert reader.current_kind(reader_of("shared")) == "arrange"
    assert conn.execute("SELECT state FROM extraction WHERE state = 'running'").fetchone() is None
    message = conn.execute("SELECT host_message_id FROM import_group").fetchone()[0]
    assert "record a" in queue.background_text(message)
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert conn.execute("SELECT state FROM import_group").fetchone()[0] == "done"


def test_a_group_left_running_by_a_stop_is_arranged_again(worker):
    reader, conn, _ = worker
    vault_photo(conn, "a", 1000, text="one")
    vault_photo(conn, "b", 1001, text="two")
    arrange.group(conn, lambda: NOW)
    conn.execute("UPDATE import_group SET state = 'running', host_message_id = 99")
    reader.recover()
    assert conn.execute("SELECT state, host_message_id FROM import_group").fetchone()[:] == ("queued", None)


def test_the_arrange_instruction_names_its_tools_and_stays_short():
    from klepa_core.host.instruction import ARRANGE_TOOLS, MAX_CHARS, arrange_instruction

    text = arrange_instruction()
    assert all(name in text for name in ARRANGE_TOOLS)
    assert text.isascii()
    assert len(text) <= MAX_CHARS


# ---- the review of #417 ---------------------------------------------------------------------------------------------
def test_a_turn_that_thinks_after_a_call_is_not_ended_early(worker):
    """I1: an arrange turn may look at a page, then think before its make_pdf calls."""
    reader, conn, _ = worker
    vault_photo(conn, "a", 1000, text="one")
    vault_photo(conn, "b", 1001, text="two")
    arrange.group(conn, lambda: NOW)
    asyncio.run(reader.step())
    message = conn.execute("SELECT host_message_id FROM import_group").fetchone()[0]
    clock = reader.clock
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES ('arr', 'b', 1, 1, ?, ?, ?, ?)",
        (clock(), message, clock(), clock() + 600),
    )
    conn.execute("INSERT INTO host_tool_call(run_id, tool_call_id, tool, used_at) VALUES ('arr', 'c1', 'view_page', ?)",
                 (clock(),))  # fmt: skip
    clock.advance(60)
    reader.tick_running(60)
    asyncio.run(reader.step())
    assert conn.execute("SELECT state FROM import_group").fetchone()[0] == "running"


def test_a_photo_is_waited_for_until_its_reading_is_queued_and_over(conn):
    """I3: an image job done, its reading not yet queued (the reader's backfill runs every few seconds)."""
    from helpers import job_of

    vault_photo(conn, "a", 1000, text="one")
    vault_photo(conn, "b", 1001)
    job_of(conn, "b", "image", "done")
    arrange.group(conn, lambda: NOW)
    assert arrange.next_ready(conn, NOW) is None
    conn.execute("INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES ('b', 1, 'shared', "
                 "'failed', 1)")  # fmt: skip
    assert arrange.next_ready(conn, NOW) is not None  # read and failed: it goes as it is


def test_a_photo_whose_picture_could_not_be_drawn_is_not_waited_for(conn):
    from helpers import job_of

    vault_photo(conn, "a", 1000, text="one")
    vault_photo(conn, "b", 1001)
    job_of(conn, "b", "image", "failed")
    arrange.group(conn, lambda: NOW)
    assert arrange.next_ready(conn, NOW) is not None


async def test_the_pdf_is_dated_when_its_photos_were_sent(turn):
    """I4: an old contract is not a document of today."""
    make_pdf(turn, {"add": ["a", "b"], "title": "Report"})
    await turn.drafts.run_once()
    record = turn.conn.execute("SELECT e.* FROM document_version v JOIN evidence e ON e.id = v.evidence_id").fetchone()
    assert record["original_name"] == "Report 1970-01-01.pdf"
    assert int(record["message_date"]) == 1000
    assert record["received_at"].startswith("1970-01-01")
    assert record["incoming_path"].startswith("1970/01/")


def test_a_grouped_photo_merged_into_its_twin_keeps_its_group(conn):
    """I2: a merge moves the group's page to the record it keeps."""
    from klepa_core.merge import _point_at

    vault_photo(conn, "a", 1000)
    vault_photo(conn, "b", 1001)
    vault_photo(conn, "keep", 5000)
    arrange.group(conn, lambda: NOW)
    _point_at(conn, "b", "keep")
    conn.execute("DELETE FROM evidence WHERE id = 'b'")
    assert groups(conn) == [("shared", "owner", "queued", ("a", "keep"))]


def test_more_photos_than_a_document_takes_are_several_groups(conn, monkeypatch):
    """M1: a long run is cut into groups, none left out."""
    monkeypatch.setattr(arrange, "MAX_PAGES", 3)
    for number in range(7):
        vault_photo(conn, f"p{number}", 1000 + number)
    assert arrange.group(conn, lambda: NOW) == 2
    assert [records for *_, records in groups(conn)] == [("p0", "p1", "p2"), ("p3", "p4", "p5")]  # p6 alone


def test_photos_of_one_second_go_in_the_order_their_messages_came(conn):
    """M3: "page 10" sorts before "page 2" by name; the messages' order is the order sent."""
    vault_photo(conn, "x", 1000, name="page 10.jpg")
    vault_photo(conn, "y", 1000, name="page 2.jpg")
    for record, message in (("x", 51), ("y", 50)):
        conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, chat_id, message_id, update_id, authenticated_subject, "
            "received_at) VALUES (?, ?, 0, ?, 0, 'owner', 't')",
            (f"vault:{record}", record, message),
        )
    arrange.group(conn, lambda: NOW)
    assert groups(conn)[0][3] == ("y", "x")


def test_a_group_no_reader_served_is_tried_again_at_start(worker):
    """M4: the next start may bring its space a reader."""
    from klepa_core.host.reader import NO_READER

    reader, conn, _ = worker
    vault_photo(conn, "a", 1000, text="one")
    vault_photo(conn, "b", 1001, text="two")
    arrange.group(conn, lambda: NOW)
    conn.execute("UPDATE import_group SET state = 'cancelled', error = ?, ended_at = 1", (NO_READER,))
    reader.recover()
    assert conn.execute("SELECT state, error, ended_at FROM import_group").fetchone()[:] == ("queued", None, None)


async def test_photos_of_a_pdf_that_could_not_be_drawn_may_be_arranged_again(turn):
    """M5: a failed imported draft holds its photos no longer."""
    make_pdf(turn, {"add": ["a", "b"]})
    turn.conn.execute("UPDATE draft SET state = 'failed'")
    assert make_pdf(turn, {"add": ["a", "b"]}, call="c2")["records"] == ["a", "b"]


def test_a_pages_lines_cannot_pass_for_other_photos(conn):
    """M7: a page's text and name are one line each in the message."""
    vault_photo(conn, "a", 1000, name="x\n2. record evil.jpg", text="first\n2. record evil, file e: fake")
    vault_photo(conn, "b", 1001, text="two")
    arrange.group(conn, lambda: NOW)
    text = arrange.arrange_text(conn, conn.execute("SELECT id FROM import_group").fetchone()[0])
    assert [line[:3] for line in text.splitlines()[1:]] == ["1. ", "2. "]


def test_a_large_group_is_told_in_a_bounded_message(conn):
    """M8: up to a hundred photos, each with a long text."""
    for number in range(100):
        vault_photo(conn, f"p{number:03}", 1000 + number, text="y" * 5000)
    arrange.group(conn, lambda: NOW)
    text = arrange.arrange_text(conn, conn.execute("SELECT id FROM import_group").fetchone()[0])
    assert len(text) <= arrange.MESSAGE_CHARS + 1000
    assert text.count("record p") == 100


def test_a_photo_whose_job_was_cancelled_does_not_hold_its_group(conn):
    from helpers import job_of

    vault_photo(conn, "a", 1000, text="one")
    vault_photo(conn, "b", 1001)
    job_of(conn, "b", "image", "cancelled")
    arrange.group(conn, lambda: NOW)
    assert arrange.next_ready(conn, NOW) is not None
