"""A paper Klepa kept out of a mail (#986): a record of the person's own, which waits until they said whose it is."""

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import klepa_core
from helpers import MEMBER, OWNER, record
from klepa_core import db, filing, matters, merge, papers
from klepa_core.documents import DocumentsFolder
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore, IncomingFile
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host import extraction
from klepa_core.host.tools import ToolRefused
from klepa_core.search import find
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (box is a fixture)

KEY = b"k" * 32
DATA = b"%PDF a ticket"
SHA = hashlib.sha256(DATA).hexdigest()
TICKET = papers.Paper("tickets@rail.example", "Rail <tickets@rail.example>", "Your ticket", "ticket")
NOW = time.time()


@pytest.fixture
def store(core_db):
    cfg, conn, _ = core_db
    cfg.incoming_dir.mkdir(mode=0o700, exist_ok=True)
    return EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, KEY, cfg.timezone, EventLog(conn))


async def keep(store, tmp_path, *, waits=True, person="owner", space=None, data=DATA, number=1, paper=TICKET):
    source = tmp_path / "taken.pdf"
    source.write_bytes(data)
    space = space or f"personal:{person}"
    key = papers.key_of(person, space, "<1@rail.example>", number, hashlib.sha256(data).hexdigest())
    return await store.ingest_mail(
        key, person_id=person, space_id=space, name="Ticket.pdf", mime="application/pdf", source=source,
        paper=paper, waits=waits,
    )  # fmt: skip


def sending(message_id=7, *, space="shared", person="owner", data=DATA, album=None, caption=None):
    chat = {"owner": OWNER, "member": MEMBER}[person]
    return IncomingFile(
        update_id=1000 + message_id, chat_id=chat, message_id=message_id, message_date=int(NOW), person_id=person,
        space_id=space, kind="file", original_name="Sent.pdf", mime="application/pdf", data=data, file_id="F",
        file_unique_id="U", media_group_id=album, caption=caption,
    )  # fmt: skip


def now_is(store, evidence_id):
    return store.conn.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()


def ready(store, *, update="done"):
    """The gatekeeper's own rule of what may be copied, merged or joined."""
    journal = SimpleNamespace(state=lambda update_id: update)
    self = SimpleNamespace(store=store, journal=journal, cfg=SimpleNamespace(album_quiet_seconds=60.0))
    return lambda row: Gatekeeper._ready_to_copy(self, row)


def text(store, evidence_id, words="the train goes on 2027-02-10"):
    store.conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, 'x', ?)",
        (evidence_id, words, NOW),
    )


def settle(store, evidence_id, space="personal:owner", now=NOW):
    with db.transaction(store.conn):
        return papers.settle(store.conn, evidence_id, space, now)


# ---- kept ------------------------------------------------------------------------------------------------------------
async def test_a_paper_is_kept_with_what_the_mail_said(store, tmp_path):
    row, new = await keep(store, tmp_path)
    assert new
    assert (row["channel"], row["space_id"], row["authenticated_subject"]) == ("mail", "personal:owner", "owner")
    assert (row["kind"], row["original_name"], row["mime"], row["sha256"]) == (
        "file", "Ticket.pdf", "application/pdf", SHA,
    )  # fmt: skip
    assert (store.incoming_dir / row["incoming_path"]).read_bytes() == DATA
    kept = store.conn.execute("SELECT * FROM mail_paper").fetchone()
    assert (kept["evidence_id"], kept["person_id"], kept["sender"], kept["kind"], kept["settled_at"]) == (
        row["id"], "owner", "tickets@rail.example", "ticket", None,
    )  # fmt: skip
    assert papers.waits(store.conn, row["id"])
    assert [hit.evidence_id for hit in find(store.conn, ("personal:owner",), merge.LIVE, ["ticket"], 5)] == [row["id"]]
    assert not papers.waits(store.conn, (await keep(store, tmp_path, waits=False, data=b"another"))[0]["id"])


async def test_kept_twice_is_one_record(store, tmp_path):
    first, _ = await keep(store, tmp_path)
    again, new = await keep(store, tmp_path)
    assert (again["id"], new) == (first["id"], False)
    other, new = await keep(store, tmp_path, number=2)  # the same file, a second time in the mail
    assert (other["id"], new) == (first["id"], False)
    assert len([one for one in store.incoming_dir.rglob("*") if one.is_file()]) == 1


async def test_the_same_bytes_in_the_shared_space(store, tmp_path):
    sent = await store.ingest(sending(person="member"))
    found, new = await keep(store, tmp_path)
    assert (found["id"], new) == (sent["id"], False)


async def test_the_persons_own_that_waits_is_found_before_the_shared_one(store, tmp_path):
    waiting, _ = await keep(store, tmp_path)
    await store.ingest(sending(person="member"))
    assert papers.already(store.conn, "owner", SHA)["id"] == waiting["id"]


async def test_the_same_bytes_at_the_other_member_only(store, tmp_path):
    await store.ingest(sending(person="member", space="personal:member"))
    assert papers.already(store.conn, "owner", SHA) is None
    _, new = await keep(store, tmp_path)
    assert new


async def test_for_all_though_they_have_it_for_themselves(store, tmp_path):
    """Whether they may is not the store's to say: it makes what it is told to."""
    own, _ = await keep(store, tmp_path, waits=False)
    shared, new = await keep(store, tmp_path, waits=False, space="shared")
    assert new
    assert shared["id"] != own["id"]


def test_a_key_is_of_all_its_parts():
    one = papers.key_of("owner", "shared", "<a>", 11, "b")
    assert one.startswith("mail:")
    assert one != papers.key_of("owner", "shared", "<a>1", 1, "b")
    assert one != papers.key_of("member", "shared", "<a>", 11, "b")


# ---- it waits --------------------------------------------------------------------------------------------------------
async def test_a_paper_that_waits_is_not_read_for_facts(store, tmp_path):
    row, _ = await keep(store, tmp_path)
    text(store, row["id"])
    assert extraction.backfill(store.conn, lambda: NOW) == 0
    store.conn.execute(  # one queued all the same
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, ?, ?, 'queued', 1)",
        (row["id"], extraction.text_hash(store.conn, row["id"]), row["space_id"]),
    )
    assert extraction.next_ready(store.conn, NOW) is None
    assert settle(store, row["id"])
    assert extraction.next_ready(store.conn, NOW, people_only=True)["evidence_id"] == row["id"]


async def test_a_paper_that_waits_is_not_copied(store, tmp_path):
    row, _ = await keep(store, tmp_path)
    assert await store.copy_pending(ready(store)) == 0
    settle(store, row["id"], "shared")
    assert await store.copy_pending(ready(store)) == 1
    assert now_is(store, row["id"])["documents_path"].startswith("Shared/")


async def test_a_paper_that_waits_is_not_merged(store, tmp_path):
    row, _ = await keep(store, tmp_path)
    await store.ingest(sending(space="personal:owner", album="A"))  # an album's item joins nothing at first
    assert store.merge_settled(lambda one: ready(store)(one) if one["channel"] == "mail" else True) == 0
    settle(store, row["id"])
    assert store.merge_settled(lambda one: True) == 1


@pytest.mark.parametrize("space", ["shared", "personal:owner"])
async def test_settled_it_goes_the_usual_way(store, tmp_path, space):
    row, _ = await keep(store, tmp_path)
    text(store, row["id"])
    assert settle(store, row["id"], space, NOW + 5)
    after = now_is(store, row["id"])
    assert (after["space_id"], after["state"]) == (space, "stored")
    assert extraction.backfill(store.conn, lambda: NOW) == 1
    assert store.conn.execute("SELECT space_id FROM extraction").fetchone()[0] == space
    other = "personal:owner" if space == "shared" else "shared"
    assert not settle(store, row["id"], other)  # once
    assert now_is(store, row["id"])["space_id"] == space


async def test_a_ticket_settled_after_a_day_is_told(store, tmp_path):
    """Its day counts from their choice: found an hour after it, the filing is a fresh one, which is told."""
    row, _ = await keep(store, tmp_path)
    store.conn.execute("UPDATE evidence SET received_at = ?", (datetime.fromtimestamp(NOW - 86400, UTC).isoformat(),))
    settle(store, row["id"])
    found = store.conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, 'h', ?, 'done', 1)",
        (row["id"], "personal:owner"),
    ).lastrowid
    store.conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, "
        "source_evidence_id, quote, status, derived_under_external, created_by, created_at) "
        "VALUES ('f', 1, 'personal:owner', 's', 'date:due', '2027-02-10', 'record', ?, 'q', 'extracted', 0, 'owner', "
        "1)",
        (row["id"],),
    )
    assert filing.queue_for(store.conn, found, NOW + 3600)
    assert store.conn.execute("SELECT fresh FROM filing").fetchone()[0] == 1
    said = filing.filing_text(
        store.conn, found, {"owner": "Nora"}, datetime.fromtimestamp(NOW, UTC).date(), UTC, NOW
    ).splitlines()[0]
    assert "came by mail from tickets@rail.example, kept by Nora" in said
    store.conn.execute("UPDATE mail_paper SET sender = NULL")
    said = filing.filing_text(store.conn, found, {"owner": "Nora"}, datetime.fromtimestamp(NOW, UTC).date(), UTC, NOW)
    assert "came by mail from a sender nobody vouches for, kept by Nora" in said
    assert "Rail" not in said


async def test_its_person_may_see_a_paper_that_waits_but_build_nothing_on_it(box, tmp_path):  # noqa: F811
    conn = box[0].conn
    (tmp_path / "in").mkdir()
    store = EvidenceStore(conn, tmp_path / "in", tmp_path / "docs", KEY, "Europe/Berlin", EventLog(conn))
    row, _ = await keep(store, tmp_path)
    text(store, row["id"], "valid until 07.11.2027")
    conn.execute("INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, 'pdf', 'done', 1, 1)",
                     (row["id"],))  # fmt: skip
    turn(box, OWNER, "run-1", "keep that ticket", 10)
    assert json.loads(call(box, "get", {"id": row["id"]}).text)["from"] == "by mail, kept by " + box[0].names["owner"]
    assert call(box, "search", {"query": "ticket"})["results"][0]["from"].startswith("by mail, kept by ")
    fact = {"record": row["id"], "statement": "the ticket is valid until 2027-11-07", "quote": "valid until 07.11.2027",
            "about": "ticket", "about_type": "document", "field": "date", "value": "2027-11-07"}  # fmt: skip
    matter = call(box, "matter", {"title": "The trip", "private": True})["id"]
    todo = call(box, "plan", {"text": "send the ticket", "private": True})["id"]
    tries = [
        ("remember", fact),
        ("matter", {"id": matter, "title": "The trip", "records": [row["id"]]}),
        ("done", {"id": todo, "evidence": row["id"]}),
    ]
    turn(box, OWNER, "run-2", "and note it", 11)
    for tool, params in tries:
        with pytest.raises(ToolRefused, match="whose it is"):
            call(box, tool, params, run_id="run-2")
    with db.transaction(conn):
        papers.settle(conn, row["id"], "personal:owner", NOW)
    assert call(box, "remember", fact, run_id="run-2")["status"] == "remembered"


# ---- sent in the chat afterwards -------------------------------------------------------------------------------------
@pytest.mark.parametrize("space", ["shared", "personal:owner"])
async def test_sent_in_the_chat_while_it_waits(store, tmp_path, space):
    """It is the paper they sent, wherever that goes: one record, one reading."""
    row, _ = await keep(store, tmp_path)
    sent = await store.ingest(sending(space=space, caption="for the trip"), ready(store))
    assert sent["id"] == row["id"]
    assert (sent["channel"], sent["space_id"], sent["chat_id"], sent["message_id"], sent["update_id"]) == (
        "telegram", space, OWNER, 7, 1007,
    )  # fmt: skip
    assert (sent["message_date"], sent["caption"]) == (int(NOW), "for the trip")
    assert store.arrival(f"telegram:{OWNER}:7")["evidence_id"] == row["id"]
    assert store.conn.execute("SELECT COUNT(*) FROM mail_paper").fetchone()[0] == 0
    assert [hit.evidence_id for hit in find(store.conn, (space,), merge.LIVE, ["trip"], 5)] == [row["id"]]
    assert not settle(store, row["id"])  # an answer that comes late changes nothing
    assert (await store.ingest(sending(space=space), ready(store)))["id"] == row["id"]
    assert store.conn.execute("SELECT COUNT(*) FROM arrival").fetchone()[0] == 1


async def test_sent_in_the_chat_it_is_theirs(store, tmp_path):
    row, _ = await keep(store, tmp_path, waits=False)
    sent = await store.ingest(sending(space="personal:owner"), ready(store))
    assert (sent["id"], sent["channel"], sent["update_id"]) == (row["id"], "telegram", 1007)
    assert store.conn.execute("SELECT COUNT(*) FROM mail_paper").fetchone()[0] == 0


async def test_sent_in_the_chat_for_all_what_they_kept_for_themselves(store, tmp_path):
    row, _ = await keep(store, tmp_path, waits=False)
    sent = await store.ingest(sending(), ready(store))
    assert sent["id"] != row["id"]
    assert now_is(store, row["id"])["space_id"] == "personal:owner"


async def test_sent_in_the_chat_before_it_was_copied_is_copied(store, tmp_path):
    row, _ = await keep(store, tmp_path)
    await store.ingest(sending(), ready(store))
    assert await store.copy_pending(ready(store, update="answering")) == 0
    assert await store.copy_pending(ready(store)) == 1
    assert now_is(store, row["id"])["documents_path"].startswith("Shared/")


async def test_another_members_sending_leaves_a_paper_that_waits(store, tmp_path):
    row, _ = await keep(store, tmp_path)
    sent = await store.ingest(sending(person="member"), ready(store))
    assert sent["id"] != row["id"]
    assert papers.waits(store.conn, row["id"])


async def test_an_albums_item_leaves_a_paper_that_waits(store, tmp_path):
    row, _ = await keep(store, tmp_path)
    assert (await store.ingest(sending(album="A"), ready(store)))["id"] != row["id"]


async def test_a_twin_from_the_chat_wins(store, tmp_path):
    """The copy asks the journal by the update of the chat's: a mail has none."""
    row, _ = await keep(store, tmp_path, waits=False, space="shared")
    twin = await store.ingest(sending(album="A"))
    assert twin["id"] != row["id"]
    assert store.merge_settled(lambda one: True) == 1
    kept = now_is(store, row["id"])
    assert (kept["channel"], kept["chat_id"], kept["message_id"], kept["update_id"], kept["message_date"]) == (
        "telegram", OWNER, 7, 1007, int(NOW),
    )  # fmt: skip
    assert store.conn.execute("SELECT COUNT(*) FROM mail_paper").fetchone()[0] == 0
    assert await store.copy_pending(ready(store)) == 1
    assert await store.clean_merged() == 1
    assert not (store.incoming_dir / twin["incoming_path"]).exists()


# ---- every place that asks how a record came -------------------------------------------------------------------------
def test_every_place_that_asks_how_a_record_came_is_decided_on():
    """`mail` is a person's paper, so most of these take it; a new place has to be thought about, then named here."""
    root = Path(klepa_core.__file__).parent
    asks = re.compile(r"""channel(?:"\]|'\])?\s*(?:=|!=|==|IN|in|NOT IN)\s*\(?["'](?:telegram|vault|core|mail)["']""")
    found = {
        str(path.relative_to(root)): len(asks.findall(path.read_text(encoding="utf-8")))
        for path in root.rglob("*.py")
        if asks.search(path.read_text(encoding="utf-8"))
    }
    assert found == {
        "db.py": 3,  # migrations
        "evidence.py": 4,  # what a sending writes and looks for: the same photo in the chat, their paper of a mail
        "keeping.py": 1,  # the record of a chat's message, by its number: a mail has none
        "filing.py": 2,  # fresh; and who it came from
        "gatekeeper/service.py": 3,  # copied and merged when
        "host/arrange.py": 8,  # the old Klepa's photos
        "host/extraction.py": 1,  # Core's own that the old Klepa had
        "host/pictures.py": 1,  # Core's own
        "host/reader.py": 4,  # the archive's pace: the old Klepa's
        "host/tools.py": 4,  # Core's own; a reply to the message it came with; by mail
        "papers.py": 1,  # what it says is a stranger's
        "merge.py": 5,  # the paper of a mail that was sent in the chat too
        "restore.py": 2,  # which message a card names
        "retention.py": 1,  # voice messages of the old Klepa
        "workflow_buttons.py": 1,  # beside the message it came with
    }


def test_the_filed_alone_rule_takes_a_paper_of_a_mail(core_db):
    _, conn, _ = core_db
    record(conn, "r1", chat_id=OWNER, message_id=1)
    conn.execute("UPDATE evidence SET channel = 'mail', received_at = ?",
                 (datetime.fromtimestamp(NOW - 60, UTC).isoformat(),))  # fmt: skip
    extracted = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES ('r1', 'h', 'shared', "
        "'done', 1)"
    ).lastrowid
    conn.execute("INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, 'r1', 1, 'done', "
                 "1)", (extracted,))  # fmt: skip
    matter = conn.execute(
        "INSERT INTO matter(space_id, title, state, notes, created_by, created_at, updated_at, filed_in) "
        "VALUES ('shared', 'Trip', 'open', '', 'owner', 1, 1, ?)", (extracted,)
    ).lastrowid  # fmt: skip
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, 'r1', 'klepa', 1)", (matter,)
    )
    assert matters.filed_alone(conn, "shared", "r1", "owner", NOW, NOW) == matter


def test_schema_65_adds_the_papers_of_mails(tmp_path, make_config):
    conn = db.connect(tmp_path / "older.db")
    with pytest.MonkeyPatch.context() as older:
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        assert db.migrate(conn) == 75
    db.seed(conn, make_config())
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 64
    db.migrate(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(mail_paper)")}
    assert columns >= {"evidence_id", "person_id", "sender", "asked_at", "settled_at"}
    conn.execute("INSERT INTO mail_answer VALUES ('owner', 'a@b.example', 'ticket', 1, 1)")
    assert merge.merge_all(conn) == 0
    assert DocumentsFolder(tmp_path) is not None


def test_schema_69_adds_the_bills(tmp_path, make_config):
    conn = db.connect(tmp_path / "older.db")
    with pytest.MonkeyPatch.context() as older:
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 68
    for one, settled in (("w1", None), ("s1", 5.0)):
        record(conn, one, chat_id=OWNER, message_id=len(one) if settled else 7)
        conn.execute(
            "INSERT INTO mail_paper(evidence_id, person_id, shown, subject, kind, created_at, settled_at) "
            "VALUES (?, 'owner', '', '', 'bill', 1, ?)",
            (one, settled),
        )
    assert db.migrate(conn) == 75
    rows = conn.execute("SELECT settled_at, accepted_at, payees FROM mail_paper ORDER BY evidence_id").fetchall()
    assert [tuple(row) for row in rows] == [(5.0, None, None), (None, None, None)]
    conn.execute("INSERT INTO mail_payee VALUES ('owner', 'a@b.example', 'DE1', 1, 1)")
    conn.execute("INSERT INTO mail_muted VALUES ('owner', 'a@b.example', 1)")
