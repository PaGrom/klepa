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
from test_reader import Alerts, Gate, Resets, saved, states  # noqa: F401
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
    vault_photo(conn, "c", 1002)  # a later import: the group was made already, and a photo alone makes none
    assert arrange.group(conn, lambda: NOW) == 0
    assert groups(conn) == [("shared", "owner", "queued", ("a", "b"))]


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
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=clock)
    reader = Reader(conn, queue, Gate(), Resets(), EventLog(conn), alerts=Alerts(), album_quiet=60.0, clock=clock)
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
