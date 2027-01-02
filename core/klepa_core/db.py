"""core.db: one SQLite database for Core state (docs/architecture.md: D16)."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import Config
from .names import sanitize_original_name
from .search import fold_sql, latin_copy

SCHEMA_V1 = (
    """CREATE TABLE member (
        person_id TEXT PRIMARY KEY,
        telegram_id INTEGER NOT NULL UNIQUE,
        name TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('owner','member')))""",
    """CREATE TABLE space (
        space_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('shared','personal')),
        owner_person_id TEXT REFERENCES member(person_id),
        folder TEXT NOT NULL UNIQUE)""",
    """CREATE TABLE evidence (
        id TEXT PRIMARY KEY,
        space_id TEXT NOT NULL REFERENCES space(space_id),
        kind TEXT NOT NULL CHECK (kind IN ('file','photo','voice','audio','video','text')),
        original_name TEXT,
        disk_name TEXT,
        incoming_path TEXT,
        documents_path TEXT,
        mime TEXT,
        size INTEGER,
        sha256 TEXT,
        received_at TEXT NOT NULL,
        message_date INTEGER,
        channel TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        update_id INTEGER NOT NULL,
        file_id TEXT,
        file_unique_id TEXT,
        media_group_id TEXT,
        authenticated_subject TEXT NOT NULL REFERENCES member(person_id),
        claimed_subject TEXT,
        ingest_key TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN
            ('stored','processing','processed','failed','quarantined','too_large','expired','deleted')),
        copy_state TEXT NOT NULL DEFAULT 'pending' CHECK (copy_state IN ('pending','copied','failed','none')),
        caption TEXT,
        tags TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE outbound (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT NOT NULL UNIQUE,
        origin TEXT NOT NULL CHECK (origin IN ('core','host')),
        method TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        payload TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('PENDING','SENDING','CONFIRMED','RETRY_WAIT','UNKNOWN','FAILED')),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL,
        telegram_message_id INTEGER,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""",
    """CREATE TABLE event_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        data TEXT NOT NULL)""",
    "CREATE INDEX evidence_copy_state ON evidence(copy_state)",
    "CREATE INDEX outbound_state ON outbound(state, next_attempt_at)",
)

SCHEMA_V2 = (
    "ALTER TABLE outbound ADD COLUMN bot TEXT NOT NULL DEFAULT 'family' CHECK (bot IN ('family','service'))",
    """CREATE TABLE service_binding (
        person_id TEXT PRIMARY KEY REFERENCES member(person_id),
        chat_id INTEGER NOT NULL UNIQUE,
        bound_at TEXT NOT NULL)""",
    """CREATE TABLE button_action (
        id TEXT PRIMARY KEY,
        action TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        outbound_key TEXT NOT NULL REFERENCES outbound(idempotency_key),
        expires_at REAL NOT NULL,
        used_at TEXT)""",
    """CREATE TABLE alert_state (
        class TEXT PRIMARY KEY,
        last_sent_at REAL NOT NULL)""",
    # AUTOINCREMENT: a generation number is never handed out twice, even after its row is removed (D24).
    """CREATE TABLE snapshot (
        generation INTEGER PRIMARY KEY AUTOINCREMENT,
        day TEXT NOT NULL,
        created_at TEXT NOT NULL,
        sha256 TEXT,
        size INTEGER,
        integrity TEXT,
        copied_at TEXT)""",
    """CREATE TABLE job_run (
        name TEXT PRIMARY KEY,
        last_day TEXT NOT NULL)""",
    "CREATE INDEX outbound_bot_state ON outbound(bot, state, next_attempt_at)",
)

# Stage 1c: the host behind the gatekeeper (docs/architecture.md: Host interface). No message text is stored here:
# core.db goes into snapshots, so a served message is built from the inbound journal when it is issued.
SCHEMA_V3 = (
    """CREATE TABLE host_message (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_update_id INTEGER UNIQUE,
        kind TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        sender_id INTEGER NOT NULL,
        date INTEGER NOT NULL,
        forwarded INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        answered_at REAL,
        UNIQUE (chat_id, message_id))""",
    # update_id is never handed out twice, not even after a restore: max(previous + 1, unix time).
    """CREATE TABLE host_update (
        update_id INTEGER PRIMARY KEY,
        host_message_id INTEGER NOT NULL UNIQUE REFERENCES host_message(id),
        issued_at REAL NOT NULL,
        acked_at REAL)""",
    """CREATE TABLE host_run (
        run_id TEXT PRIMARY KEY,
        boot_id TEXT NOT NULL,
        chat_id INTEGER,
        sender_id INTEGER,
        prompt_built_at REAL,
        host_message_id INTEGER REFERENCES host_message(id),
        registered_at REAL,
        expires_at REAL)""",
    """CREATE TABLE host_notice (
        chat_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        sent_at REAL NOT NULL,
        PRIMARY KEY (chat_id, kind))""",
    """CREATE TABLE host_setting (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL)""",
    "CREATE INDEX host_message_chat ON host_message(chat_id, id)",
    "CREATE INDEX outbound_origin_state ON outbound(origin, state)",
)

# Stage 2a: the model's calls of Core's tools. A call id is used once (spec 4.5); no parameters are kept here.
SCHEMA_V4 = (
    """CREATE TABLE host_tool_call (
        run_id TEXT NOT NULL,
        tool_call_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        used_at REAL NOT NULL,
        PRIMARY KEY (run_id, tool_call_id))""",
    "ALTER TABLE host_run ADD COLUMN ended_at REAL",
    "ALTER TABLE host_run ADD COLUMN succeeded INTEGER",
)

# Stage 2b: attachments read in a sandbox (spec 5.4, 5.6, 6.1 item 4). A job per original, with a note when a limit
# left part of the original unread; the texts it yields, a page each; and the search index over the names, captions
# and texts of every record (page 0: name and caption). The texts are records of their originals, kept here like them
# (spec 5.3).
SCHEMA_V5 = (
    """CREATE TABLE job (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        evidence_id TEXT NOT NULL UNIQUE REFERENCES evidence(id),
        kind TEXT NOT NULL CHECK (kind IN ('voice', 'video', 'pdf', 'image', 'document', 'sheet', 'text')),
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        pages INTEGER,
        note TEXT,
        created_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL)""",
    "CREATE INDEX job_state ON job(state, id)",
    """CREATE TABLE evidence_text (
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        page INTEGER NOT NULL CHECK (page >= 1),
        text TEXT NOT NULL,
        extractor TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (evidence_id, page))""",
    """CREATE VIRTUAL TABLE evidence_fts USING fts5(
        body, name, caption, evidence_id UNINDEXED, page UNINDEXED,
        tokenize = 'unicode61 remove_diacritics 2')""",
    "INSERT INTO evidence_fts(body, name, caption, evidence_id, page) "
    f"SELECT '', {fold_sql("COALESCE(original_name, '')")}, {fold_sql("COALESCE(caption, '')")}, id, 0 FROM evidence",
)


# Stage 2b-2: an attachment given to the host as text (spec 6.1 items 4-6). A batch of attachments is one host message
# whose items are its originals; it is issued once their reading ends, the person may cancel it, and Core's interim
# message about it ("listening…") is known by its outbound key and what it says now. A cancel word Core took is a host
# message of its own kind that the host is never given.
SCHEMA_V6 = (
    """CREATE TABLE host_message_item (
        host_message_id INTEGER NOT NULL REFERENCES host_message(id),
        position INTEGER NOT NULL,
        evidence_id TEXT NOT NULL UNIQUE REFERENCES evidence(id),
        PRIMARY KEY (host_message_id, position))""",
    "ALTER TABLE host_message ADD COLUMN cancelled_at REAL",
    "ALTER TABLE host_message ADD COLUMN interim_key TEXT",
    "ALTER TABLE host_message ADD COLUMN interim_state TEXT",
    "CREATE INDEX host_message_reading ON host_message(id) WHERE kind = 'attachment' AND answered_at IS NULL",
    "CREATE INDEX host_message_interim ON host_message(id) WHERE interim_state = 'shown'",
)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA fullfsync=ON")
    conn.execute("PRAGMA checkpoint_fullfsync=ON")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# Stage 2c-1: a document made from photos (spec 6.1 item 4, make_pdf). A draft holds a person's pages; each change is a
# revision with its own pages, and its PDF a version of the document: a record Core derived, which names its sources.
# A batch is looked at once for a draft; the batches closed before this stage are not. Version 7's sheets and buttons
# are no longer used since version 8 (draft_sheet stays, unused).
SCHEMA_V7 = (
    """CREATE TABLE draft (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        state TEXT NOT NULL CHECK (state IN ('open', 'building', 'done', 'declined', 'failed')),
        revision INTEGER NOT NULL DEFAULT 1,
        reply_to INTEGER,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL)""",
    """CREATE TABLE draft_page (
        draft_id INTEGER NOT NULL REFERENCES draft(id),
        revision INTEGER NOT NULL,
        position INTEGER NOT NULL,
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        PRIMARY KEY (draft_id, revision, position))""",
    """CREATE TABLE draft_sheet (
        draft_id INTEGER NOT NULL REFERENCES draft(id),
        revision INTEGER NOT NULL,
        outbound_key TEXT,
        unbuttoned INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (draft_id, revision))""",
    "CREATE INDEX draft_sheet_buttoned ON draft_sheet(draft_id) WHERE unbuttoned = 0",
    """CREATE TABLE document_version (
        draft_id INTEGER NOT NULL REFERENCES draft(id),
        version INTEGER NOT NULL,
        revision INTEGER NOT NULL,
        evidence_id TEXT NOT NULL UNIQUE REFERENCES evidence(id),
        created_at REAL NOT NULL,
        PRIMARY KEY (draft_id, version),
        UNIQUE (draft_id, revision))""",
    "CREATE INDEX draft_open ON draft(state) WHERE state IN ('open', 'building')",
    "ALTER TABLE evidence ADD COLUMN derived_from TEXT",
    "ALTER TABLE host_message ADD COLUMN draft_id INTEGER REFERENCES draft(id)",
    "ALTER TABLE host_message ADD COLUMN draft_revision INTEGER",
    "ALTER TABLE host_message ADD COLUMN draft_checked INTEGER NOT NULL DEFAULT 0",
    "UPDATE host_message SET draft_checked = 1",
    "CREATE INDEX host_message_unchecked ON host_message(id) WHERE kind = 'attachment' AND draft_checked = 0",
)

# Stage 2c-1 reworked (the owner, 2026-10-27): no sheet to check; the PDF of the revision the model ordered goes out
# after its answer.
SCHEMA_V8 = (
    "ALTER TABLE draft ADD COLUMN ordered INTEGER",  # the revision the model ordered
    "ALTER TABLE draft ADD COLUMN ordered_by INTEGER REFERENCES host_message(id)",  # the turn's message that did
)


# Stage 2c-2 (plan rev 7, spec 4.6): pictures to the model and background readings by it.
SCHEMA_V9 = (
    "ALTER TABLE draft ADD COLUMN title TEXT",  # the model's name for the document (make_pdf's title)
    # why a declined draft closed: the model said it is no document, or its pages all went into another draft
    "ALTER TABLE draft ADD COLUMN closed_reason TEXT "
    "CHECK (closed_reason IS NULL OR closed_reason IN ('model', 'merged'))",
    "UPDATE draft SET closed_reason = 'model' WHERE state = 'declined'",
    # every picture a tool returned to the model (repeats too), and the records and pages it showed
    """CREATE TABLE host_picture (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        person_id TEXT NOT NULL,
        size TEXT NOT NULL CHECK (size IN ('small', 'large', 'overview', 'strips')),
        bytes INTEGER NOT NULL,
        shown_at REAL NOT NULL)""",
    "CREATE INDEX host_picture_run ON host_picture(run_id)",
    "CREATE INDEX host_picture_chat ON host_picture(chat_id, shown_at)",
    """CREATE TABLE host_picture_record (
        picture_id INTEGER NOT NULL REFERENCES host_picture(id) ON DELETE CASCADE,
        evidence_id TEXT NOT NULL,
        page INTEGER NOT NULL,
        PRIMARY KEY (picture_id, evidence_id, page))""",
    "CREATE INDEX host_picture_record_evidence ON host_picture_record(evidence_id, page)",
    # a page's thumbnail, drawn once in the sandbox, by the original's bytes (and the PDF page)
    """CREATE TABLE thumb (
        sha256 TEXT NOT NULL,
        page INTEGER NOT NULL,
        path TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (sha256, page))""",
    # a background reading of one page by the model; host_message_id is the current attempt's message
    """CREATE TABLE reading (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        page INTEGER NOT NULL,
        space_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        host_message_id INTEGER,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        error TEXT,
        UNIQUE (evidence_id, page))""",
    "CREATE INDEX reading_queued ON reading(state, not_before) WHERE state = 'queued'",
    # the pages of a PDF that pdftotext found empty: the only PDF pages a reading may write
    """CREATE TABLE scan_page (
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        page INTEGER NOT NULL,
        PRIMARY KEY (evidence_id, page))""",
    # a reader peer whose session must be reset before its next reading
    """CREATE TABLE reader_peer (
        peer_id INTEGER PRIMARY KEY,
        needs_reset INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0)""",
    "ALTER TABLE evidence_text ADD COLUMN saved_by_reading INTEGER",
)


# Stage 3a: Klepa's memory. Entities; facts, each with its source (a record's page or a person's message), a quote
# found in it, versions sharing a key, and conflicts kept beside a fact a person stated; each person's habits of
# answering, learned only from their own words; and what memory or record went to which person's turn.
SCHEMA_V10 = (
    """CREATE TABLE entity (
        id TEXT PRIMARY KEY,
        space_id TEXT NOT NULL,
        type TEXT NOT NULL CHECK (type IN ('person', 'pet', 'vehicle', 'place', 'document', 'organization', 'other')),
        name TEXT NOT NULL,
        aliases TEXT NOT NULL DEFAULT '[]',
        person_id TEXT,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'hidden')),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL)""",
    """CREATE TABLE fact (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT NOT NULL,
        version INTEGER NOT NULL,
        space_id TEXT NOT NULL,
        entity_id TEXT REFERENCES entity(id),
        statement TEXT NOT NULL,
        field_kind TEXT,
        field_value TEXT,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('record', 'message')),
        source_evidence_id TEXT,
        source_page INTEGER,
        source_chat_id INTEGER,
        source_message_id INTEGER,
        quote TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('extracted', 'confirmed', 'hidden')),
        superseded_by INTEGER,
        conflict_with INTEGER,
        derived_under_external INTEGER NOT NULL,
        created_by TEXT NOT NULL,
        run_id TEXT,
        call_id TEXT,
        created_at REAL NOT NULL,
        UNIQUE (key, version))""",
    "CREATE INDEX fact_current ON fact(entity_id, field_kind) WHERE superseded_by IS NULL AND status != 'hidden'",
    "CREATE INDEX fact_key ON fact(key)",
    """CREATE TABLE habit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('language', 'length', 'format', 'naming', 'tone')),
        value TEXT NOT NULL,
        quote TEXT NOT NULL,
        source_chat_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'hidden')),
        superseded_by INTEGER,
        created_at REAL NOT NULL)""",
    "CREATE INDEX habit_person ON habit(person_id, status)",
    """CREATE TABLE disclosure_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at REAL NOT NULL,
        person_id TEXT NOT NULL,
        run_id TEXT,
        tool TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('record', 'fact', 'habit')),
        item TEXT NOT NULL,
        space_id TEXT NOT NULL)""",
    "CREATE INDEX disclosure_person ON disclosure_log(person_id, space_id, at)",
    # what a turn asked to forget beyond the few it may hide by itself: hidden only at the person's button
    """CREATE TABLE pending_forget (
        run_id TEXT NOT NULL,
        person_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        item TEXT NOT NULL,
        PRIMARY KEY (run_id, item))""",
)


# Item 53.5 of #53: Cyrillic and Latin find each other. The index gains a Latin copy of each row that has Cyrillic in
# it (search.latin_copy), made for the rows already there by a function the migration registers.
SCHEMA_V11 = (
    """CREATE VIRTUAL TABLE evidence_fts_v11 USING fts5(
        body, name, caption, latin, evidence_id UNINDEXED, page UNINDEXED,
        tokenize = 'unicode61 remove_diacritics 2')""",
    "INSERT INTO evidence_fts_v11(body, name, caption, latin, evidence_id, page) "
    "SELECT body, name, caption, klepa_latin_copy(body, name, caption), evidence_id, page FROM evidence_fts",
    "DROP TABLE evidence_fts",
    "ALTER TABLE evidence_fts_v11 RENAME TO evidence_fts",
)

# #62: one document per space and content; each Telegram sending of it is an arrival. Twins stored before are merged
# right after (klepa_core.merge), and the merged records' files are named for the startup cleanup.
SCHEMA_V12 = (
    """CREATE TABLE arrival (
        ingest_key TEXT PRIMARY KEY,
        evidence_id TEXT NOT NULL,
        update_id INTEGER,
        chat_id INTEGER,
        message_id INTEGER,
        message_date INTEGER,
        received_at TEXT NOT NULL,
        authenticated_subject TEXT,
        caption TEXT,
        media_group_id TEXT,
        file_id TEXT,
        file_unique_id TEXT,
        tags TEXT NOT NULL DEFAULT '[]')""",
    "CREATE INDEX arrival_message ON arrival(chat_id, message_id)",
    "CREATE INDEX arrival_record ON arrival(evidence_id)",
    """CREATE TABLE merged_record (
        old_id TEXT PRIMARY KEY,
        into_id TEXT NOT NULL,
        incoming_path TEXT,
        documents_path TEXT,
        sha256 TEXT NOT NULL,
        cleaned INTEGER NOT NULL DEFAULT 0)""",
    # a document may be in several batches now, one per sending: the sending, not the record, is in one batch only
    """CREATE TABLE host_message_item_v12 (
        host_message_id INTEGER NOT NULL REFERENCES host_message(id),
        position INTEGER NOT NULL,
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        arrival_key TEXT UNIQUE,
        PRIMARY KEY (host_message_id, position))""",
    "INSERT INTO host_message_item_v12(host_message_id, position, evidence_id, arrival_key) "
    "SELECT i.host_message_id, i.position, i.evidence_id, e.ingest_key FROM host_message_item i "
    "JOIN evidence e ON e.id = i.evidence_id",
    "DROP TABLE host_message_item",
    "ALTER TABLE host_message_item_v12 RENAME TO host_message_item",
    "CREATE INDEX host_message_item_record ON host_message_item(evidence_id)",
    "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, message_date, received_at, "
    "authenticated_subject, caption, media_group_id, file_id, file_unique_id, tags) "
    "SELECT ingest_key, id, update_id, chat_id, message_id, message_date, received_at, authenticated_subject, "
    "caption, media_group_id, file_id, file_unique_id, COALESCE(tags, '[]') FROM evidence WHERE channel = 'telegram'",
)

# stage 3b: each record extracted for facts once per text version, in the background, and the facts each extraction
# touched, so a later version can retire the facts it no longer finds
SCHEMA_V13 = (
    """CREATE TABLE extraction (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        text_hash TEXT NOT NULL,
        text_at REAL NOT NULL DEFAULT 0,
        space_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        host_message_id INTEGER,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        error TEXT,
        UNIQUE (evidence_id, text_hash))""",
    "CREATE INDEX extraction_queued ON extraction(state, not_before) WHERE state = 'queued'",
    """CREATE TABLE extraction_fact (
        extraction_id INTEGER NOT NULL REFERENCES extraction(id),
        fact_key TEXT NOT NULL,
        created INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (extraction_id, fact_key))""",
)

# stage 4a: reminders Core keeps and sends itself (spec 6.3): a reminder, each occurrence it fired once, and a reminder
# for another person that waits for its creator's button
SCHEMA_V14 = (
    """CREATE TABLE reminder (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        space_id TEXT NOT NULL,
        created_by TEXT NOT NULL REFERENCES member(person_id),
        recipients TEXT NOT NULL,
        text TEXT NOT NULL,
        rule TEXT NOT NULL,
        start_date TEXT NOT NULL,
        at_time TEXT NOT NULL,
        exact INTEGER NOT NULL,
        night_ok INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('active', 'cancelled', 'done')),
        version INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        fired_until REAL NOT NULL,
        next_due REAL,
        run_id TEXT)""",
    "CREATE INDEX reminder_due ON reminder(state, next_due)",
    """CREATE TABLE reminder_firing (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        reminder_id INTEGER NOT NULL REFERENCES reminder(id),
        version INTEGER NOT NULL,
        occurrence TEXT NOT NULL,
        due_at REAL NOT NULL,
        missed INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK (state IN ('sent', 'missed')),
        created_at REAL NOT NULL,
        UNIQUE (reminder_id, version, occurrence))""",
    """CREATE TABLE pending_reminder (
        action_id TEXT PRIMARY KEY,
        run_id TEXT,
        person_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        payload TEXT NOT NULL,
        created_at REAL NOT NULL)""",
)

# one removal per message (the owner, 2026-12-04): the call that took something off a list is marked; the old button
# for forgetting many is gone with its table
SCHEMA_V15 = (
    "ALTER TABLE host_tool_call ADD COLUMN removed INTEGER NOT NULL DEFAULT 0",
    "DROP TABLE pending_forget",
)

# stage 4b, part 1: a reminder until done (the owner, 2026-12-04): whether it repeats, and each occurrence's repeats
# and who marked it done
SCHEMA_V16 = (
    "ALTER TABLE reminder ADD COLUMN until_done INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE reminder_firing ADD COLUMN repeats INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE reminder_firing ADD COLUMN next_repeat_at REAL",
    "ALTER TABLE reminder_firing ADD COLUMN done_by TEXT",
    "ALTER TABLE reminder_firing ADD COLUMN done_at REAL",
    "CREATE INDEX reminder_firing_repeat ON reminder_firing(next_repeat_at)",
    # a habit of how the person likes to be reminded: SQLite changes a CHECK only by building the table anew
    """CREATE TABLE habit_v16 (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('language', 'length', 'format', 'naming', 'tone', 'reminding')),
        value TEXT NOT NULL,
        quote TEXT NOT NULL,
        source_chat_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'hidden')),
        superseded_by INTEGER,
        created_at REAL NOT NULL)""",
    "INSERT INTO habit_v16 SELECT * FROM habit",
    "DROP TABLE habit",
    "ALTER TABLE habit_v16 RENAME TO habit",
    "CREATE INDEX habit_person ON habit(person_id, status)",
)

# Stage 4b part 2: deadlines from documents. A reminder set for a deadline knows its fact (key and version), so a new
# version with another date asks its creator whether to move it. The archive's deadlines are offered once per space by
# a background turn (its row is the space's mark), one offer per fact, each answered by one press.
SCHEMA_V17 = (
    "ALTER TABLE reminder ADD COLUMN fact_key TEXT",
    "ALTER TABLE reminder ADD COLUMN fact_version INTEGER",
    "CREATE INDEX reminder_fact ON reminder(fact_key) WHERE fact_key IS NOT NULL",
    """CREATE TABLE deadline_digest (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        space_id TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        candidates TEXT NOT NULL,
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        error TEXT,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        sent_at REAL)""",
    """CREATE TABLE deadline_offer (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        digest_id INTEGER NOT NULL REFERENCES deadline_digest(id),
        space_id TEXT NOT NULL,
        fact_key TEXT NOT NULL,
        fact_version INTEGER NOT NULL,
        also TEXT NOT NULL DEFAULT '[]',
        line TEXT NOT NULL,
        text TEXT NOT NULL,
        remind_date TEXT NOT NULL,
        remind_time TEXT NOT NULL,
        deadline TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('offered', 'accepted', 'declined')),
        answered_by TEXT,
        created_at REAL NOT NULL,
        UNIQUE (digest_id, fact_key))""",
)


# An original Core uploaded once keeps the id Telegram gave the upload, so the next send of it needs none (the owner,
# 2026-12-05: "she would not have to send it again"). A file that came in already has Telegram's id (`file_id`).
SCHEMA_V18 = ("ALTER TABLE evidence ADD COLUMN sent_file_id TEXT",)


# Part c of #137: an archive is read for its table of contents (a job kind of its own; SQLite changes a CHECK only by
# building the table anew), and a record keeps the name a person gave it (`label`), found by search.
SCHEMA_V19 = (
    """CREATE TABLE job_v19 (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        evidence_id TEXT NOT NULL UNIQUE REFERENCES evidence(id),
        kind TEXT NOT NULL
            CHECK (kind IN ('voice', 'video', 'pdf', 'image', 'document', 'sheet', 'text', 'archive')),
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        pages INTEGER,
        note TEXT,
        created_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL)""",
    "INSERT INTO job_v19 SELECT id, evidence_id, kind, state, attempts, error, pages, note, created_at, started_at, "
    "ended_at FROM job",
    "DROP TABLE job",
    "ALTER TABLE job_v19 RENAME TO job",
    "CREATE INDEX job_state ON job(state, id)",
    "ALTER TABLE evidence ADD COLUMN label TEXT",
)


# Stage 4b part 3: what's on this week. A person's choice of the Monday summary (the owner, 2026-12-06: switched by a
# message to Klepa), and each summary, written by a background turn of the person's reader or sent as Core's template.
# attempts, uncounted and not_before are there for the Reader, which ends every background turn the same way.
SCHEMA_V20 = (
    """CREATE TABLE week_pref (
        person_id TEXT PRIMARY KEY REFERENCES member(person_id),
        mode TEXT NOT NULL CHECK (mode IN ('on', 'off', 'skip_empty')))""",
    """CREATE TABLE week_summary (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        week_start TEXT NOT NULL,
        items TEXT NOT NULL,
        template TEXT NOT NULL,
        text TEXT,
        state TEXT NOT NULL
            CHECK (state IN ('queued', 'running', 'written', 'failed', 'cancelled', 'sent', 'dropped')),
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        sent_at REAL,
        error TEXT,
        UNIQUE (person_id, week_start))""",
)


# Stage 4c part 4A: the signed privacy journal (privacy.py, D24). Rows are only ever inserted; copied_at marks the
# mirror in the documents folder.
SCHEMA_V21 = (
    """CREATE TABLE privacy_journal (
        seq INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        action TEXT NOT NULL CHECK (action IN ('hide', 'unhide')),
        item TEXT NOT NULL,
        space_id TEXT NOT NULL,
        person_id TEXT NOT NULL,
        source TEXT,
        prev TEXT NOT NULL,
        hash TEXT NOT NULL,
        signature TEXT NOT NULL,
        copied_at TEXT)""",
)


# Stage 4c part 4B: restore from a snapshot (restore.py). One row per restore, its epoch; and the records a restore
# recreated whose facts are not extracted again (a fact of theirs was hidden after the snapshot).
SCHEMA_V22 = (
    """CREATE TABLE restore (
        epoch INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        generation INTEGER NOT NULL,
        typed_generation INTEGER NOT NULL,
        typed_seq INTEGER NOT NULL,
        rollback INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('hold', 'done')),
        report TEXT NOT NULL,
        reported_at TEXT)""",
    "CREATE TABLE no_extract (evidence_id TEXT PRIMARY KEY)",
)

# stage 4c: the daily full path's own space (the spec's self-checks): `space` gains the kind 'test'. SQLite changes a
# CHECK only by a rebuild; `evidence.space_id` is the one reference, so foreign keys are off while it runs
SCHEMA_V23 = (
    """CREATE TABLE space_v23 (
        space_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('shared','personal','test')),
        owner_person_id TEXT REFERENCES member(person_id),
        folder TEXT NOT NULL UNIQUE)""",
    "INSERT INTO space_v23(space_id, kind, owner_person_id, folder) SELECT space_id, kind, owner_person_id, folder "
    "FROM space",
    "DROP TABLE space",
    "ALTER TABLE space_v23 RENAME TO space",
)

# #161: the privacy journal's entry format; entries from before it keep NULL in both
SCHEMA_V24 = (
    "ALTER TABLE privacy_journal ADD COLUMN v INTEGER",
    "ALTER TABLE privacy_journal ADD COLUMN detail TEXT",
)

# fenced delivery closed (2026-12-06): members who blocked the family bot
SCHEMA_V25 = (
    """CREATE TABLE blocked_chat (
        chat_id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL,
        since TEXT NOT NULL)""",
)

# stage 5: workflows the family teaches by example (design 2026-12-06-klepa-stage5-workflows-design.md)
SCHEMA_V26 = (
    """CREATE TABLE workflow (
        id INTEGER PRIMARY KEY,
        space_id TEXT NOT NULL REFERENCES space(space_id),
        owner_person_id TEXT NOT NULL,
        name TEXT NOT NULL,
        trigger TEXT NOT NULL CHECK (trigger IN ('document','request')),
        created_at REAL NOT NULL,
        UNIQUE (space_id, name))""",
    """CREATE TABLE workflow_version (
        workflow_id INTEGER NOT NULL REFERENCES workflow(id),
        version INTEGER NOT NULL,
        steps TEXT NOT NULL,
        describe TEXT,
        state TEXT NOT NULL
            CHECK (state IN ('proposed','active','superseded','rejected','rolled_back','dropped')),
        proposed_by TEXT NOT NULL,
        proposed_at REAL NOT NULL,
        decided_at REAL,
        PRIMARY KEY (workflow_id, version))""",
    "CREATE UNIQUE INDEX workflow_one_active ON workflow_version(workflow_id) WHERE state = 'active'",
    """CREATE TABLE workflow_run (
        id INTEGER PRIMARY KEY,
        workflow_id INTEGER NOT NULL REFERENCES workflow(id),
        version INTEGER NOT NULL,
        record_id TEXT,
        person_id TEXT NOT NULL,
        started_at REAL NOT NULL,
        ended_at REAL,
        result TEXT NOT NULL DEFAULT '[]')""",
    "CREATE INDEX workflow_run_record ON workflow_run(workflow_id, version, record_id)",
    """CREATE TABLE workflow_offer (
        record_id TEXT PRIMARY KEY,
        workflow_id INTEGER NOT NULL REFERENCES workflow(id),
        version INTEGER NOT NULL,
        fills TEXT NOT NULL DEFAULT '{}',
        person_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('offered','run','expired')))""",
    "ALTER TABLE evidence ADD COLUMN label_by TEXT",
)

# a photo merged into another of the same picture (the owner, 2026-12-07): the kept one's bytes differ from the twin's,
# so its files are cleaned against these
SCHEMA_V27 = ("ALTER TABLE merged_record ADD COLUMN kept_sha256 TEXT",)

# A burst (a comment and its forwards, the owner 2026-12-09): a text joined to the first text of its burst is served
# within that message and never on its own.
SCHEMA_V28 = ("ALTER TABLE host_message ADD COLUMN joined_to INTEGER REFERENCES host_message(id)",)
# #200: how a reminder comes again, as the person chose it: hourly or daily, a number of times or (NULL) until done
SCHEMA_V29 = (
    "ALTER TABLE reminder ADD COLUMN again_every TEXT NOT NULL DEFAULT 'hour' CHECK (again_every IN ('hour', 'day'))",
    "ALTER TABLE reminder ADD COLUMN again_times INTEGER DEFAULT 3 CHECK (again_times IS NULL OR again_times > 0)",
)

# "today" means today (the owner, 2026-12-11): a repeat's one first moment today, before its rule's own
SCHEMA_V30 = ("ALTER TABLE reminder ADD COLUMN first_at REAL",)

# Matters (design 2026-12-14-klepa-matters): every reminder hangs on an item, the thing it is about; done is the item
# occurrence's, the fact binding the item's. A matter groups items and records in free words, kinds never asked
SCHEMA_V31 = (
    """CREATE TABLE matter (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        space_id TEXT NOT NULL REFERENCES space(space_id),
        title TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL CHECK (state IN ('open', 'closed', 'removed')),
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL)""",
    """CREATE TABLE matter_record (
        matter_id INTEGER NOT NULL REFERENCES matter(id),
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        added_by TEXT NOT NULL,
        added_at REAL NOT NULL,
        PRIMARY KEY (matter_id, evidence_id))""",
    """CREATE TABLE item (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        matter_id INTEGER REFERENCES matter(id),
        space_id TEXT NOT NULL,
        created_by TEXT NOT NULL,
        text TEXT NOT NULL,
        on_date TEXT,
        at_time TEXT,
        end_date TEXT,
        rule TEXT,
        todo INTEGER NOT NULL CHECK (todo IN (0, 1)),
        state TEXT NOT NULL CHECK (state IN ('open', 'done', 'cancelled')),
        fact_key TEXT,
        fact_version INTEGER,
        source TEXT NOT NULL CHECK (source IN ('person', 'document', 'import', 'workflow')),
        added_in INTEGER,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL)""",
    """CREATE TABLE item_done (
        item_id INTEGER NOT NULL REFERENCES item(id),
        occurrence TEXT NOT NULL,
        done_by TEXT NOT NULL,
        done_at REAL NOT NULL,
        evidence TEXT,
        PRIMARY KEY (item_id, occurrence))""",
    "CREATE INDEX item_matter ON item(matter_id)",
    "CREATE INDEX item_fact ON item(fact_key) WHERE fact_key IS NOT NULL",
    "ALTER TABLE reminder ADD COLUMN item_id INTEGER REFERENCES item(id)",
    "ALTER TABLE reminder ADD COLUMN days_before INTEGER NOT NULL DEFAULT 0 CHECK (days_before >= 0)",
    "ALTER TABLE reminder_firing ADD COLUMN item_occurrence TEXT",
)
# matters PR 2/4: the reminders an item's drop took, so its undo brings back those only
SCHEMA_V32 = ("ALTER TABLE reminder ADD COLUMN dropped INTEGER NOT NULL DEFAULT 0 CHECK (dropped IN (0, 1))",)
# the owner's check of 2026-12-14: an appointment offered from a document comes once, without ✅ and ⏰
SCHEMA_V33 = ("ALTER TABLE deadline_offer ADD COLUMN todo INTEGER NOT NULL DEFAULT 1 CHECK (todo IN (0, 1))",)
# v3 phase 1b-2: a channel message no run answered, told to the person once (host/ledger.py)
SCHEMA_V34 = ("ALTER TABLE host_message ADD COLUMN missed_at REAL",)

# v3 phase 1b-2b: a ledger row that came back from the adapter's spool, and the one replay Core made of it
SCHEMA_V35 = (
    "ALTER TABLE host_message ADD COLUMN spooled_at REAL",
    "ALTER TABLE host_message ADD COLUMN replayed_at REAL",
    "ALTER TABLE host_run ADD COLUMN send_failed_at REAL",  # OpenClaw failed to send the run's reply
    # a write tool's answer for the message its run answers, by the tool and a digest of its arguments: a second run
    # of that message (OpenClaw's resume, Core's replay) gets it again and writes nothing (spec 7, review N3)
    """CREATE TABLE host_tool_effect (
        host_message_id INTEGER NOT NULL REFERENCES host_message(id),
        tool TEXT NOT NULL,
        arguments_sha256 TEXT NOT NULL,
        result TEXT NOT NULL,
        run_id TEXT NOT NULL,
        done_at REAL NOT NULL,
        PRIMARY KEY (host_message_id, tool, arguments_sha256))""",
)

# Core heard from the model of a run (its reply, or a tool call): only then does Core know whether its text was a
# forward (#313)
SCHEMA_V36 = ("ALTER TABLE host_run ADD COLUMN reached_model_at REAL",)

# v3 1b-7a (F3): Telegram took a channel run's reply: what waits for the answer (a draft's PDF) may go
SCHEMA_V37 = ("ALTER TABLE host_run ADD COLUMN reply_sent_at REAL",)

# stage 6, the move from the old Klepa: a habit or fact it knew carries the name of the file it came from (USER.md,
# MEMORY.md, a person's instructions; its chat and message are 0), and what a move made is recorded once per old item,
# so a move run again makes nothing twice
SCHEMA_V38 = (
    "ALTER TABLE habit ADD COLUMN migrated_from TEXT",
    "ALTER TABLE fact ADD COLUMN migrated_from TEXT",
    """CREATE TABLE move_applied (
        kind TEXT NOT NULL,
        ref TEXT NOT NULL,
        made TEXT NOT NULL,
        at REAL NOT NULL,
        PRIMARY KEY (kind, ref))""",
)

# #412: photos one person sent the old Klepa within a minute, brought over by the importer, are looked at together by a
# background turn that makes a PDF of each document among them; such a draft's PDF is kept, never sent
SCHEMA_V39 = (
    """CREATE TABLE import_group (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        space_id TEXT NOT NULL,
        person_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        host_message_id INTEGER,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        error TEXT)""",
    """CREATE TABLE import_group_page (
        group_id INTEGER NOT NULL REFERENCES import_group(id),
        position INTEGER NOT NULL,
        evidence_id TEXT NOT NULL UNIQUE REFERENCES evidence(id),
        PRIMARY KEY (group_id, position))""",
    "ALTER TABLE draft ADD COLUMN imported INTEGER NOT NULL DEFAULT 0",
)

# 2026-12-18: each message of a firing in the model's words, written by a turn as it fires; Core's template goes when
# none come in time (reminders.WORDS_SECONDS). One row per recipient and repeat; session_gone: its session deleted
SCHEMA_V40 = (
    """CREATE TABLE reminder_words (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        firing_id INTEGER NOT NULL REFERENCES reminder_firing(id),
        repeat_n INTEGER NOT NULL,
        person_id TEXT NOT NULL,
        buttons INTEGER NOT NULL,
        later INTEGER NOT NULL,
        fallback TEXT NOT NULL,
        facts TEXT NOT NULL,
        due_at REAL NOT NULL,
        created_at REAL NOT NULL,
        host_message_id INTEGER,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'said', 'fallback', 'dropped')),
        ended_at REAL,
        turn_over INTEGER NOT NULL DEFAULT 0,
        session_gone INTEGER NOT NULL DEFAULT 0,
        UNIQUE (firing_id, repeat_n, person_id))""",
)

# #401: an original whose reading failed, set aside by the owner from the "needs attention" list: off it and its count
SCHEMA_V41 = ("ALTER TABLE evidence ADD COLUMN unread_set_aside_at TEXT",)

# #429: a date that comes again (a birthday, a yearly payment) keeps its repeat, and so does its offer. The archive's
# deadlines are offered by a digest each month, not once per space, so a space has many digests (SQLite drops a UNIQUE
# only by building the table anew); what a done digest showed is not shown again (`deadline_considered`).
SCHEMA_V42 = (
    "ALTER TABLE fact ADD COLUMN repeat TEXT",
    "ALTER TABLE deadline_offer ADD COLUMN repeat TEXT",
    """CREATE TABLE deadline_digest_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        space_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        candidates TEXT NOT NULL,
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        error TEXT,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        sent_at REAL)""",
    "INSERT INTO deadline_digest_new SELECT id, space_id, state, candidates, host_message_id, attempts, uncounted, "
    "not_before, error, queued_at, started_at, ended_at, sent_at FROM deadline_digest",
    "DROP TABLE deadline_digest",
    "ALTER TABLE deadline_digest_new RENAME TO deadline_digest",
    "CREATE INDEX deadline_digest_space ON deadline_digest(space_id, id)",
    """CREATE TABLE deadline_considered (
        fact_key TEXT PRIMARY KEY,
        digest_id INTEGER NOT NULL REFERENCES deadline_digest(id),
        at REAL NOT NULL)""",
    "INSERT OR IGNORE INTO deadline_considered(fact_key, digest_id, at) SELECT j.value, d.id, "
    "COALESCE(d.ended_at, d.queued_at) FROM deadline_digest d, json_each(d.candidates) j WHERE d.state = 'done' "
    "ORDER BY d.id",
)


def _v42(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys=OFF")  # outside a transaction, or it does nothing
    try:
        with transaction(conn):
            for statement in SCHEMA_V42:
                conn.execute(statement)
            if conn.execute("PRAGMA foreign_key_check(deadline_offer)").fetchall():  # the one table referencing it
                raise sqlite3.IntegrityError("a reference broke while deadline_digest was rebuilt")
            conn.execute("INSERT INTO schema_version(version) VALUES (42)")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


# #392: a voice note's audio is removed after `[retention] voice_days`; the record and its transcript stay. An
# imported record counts from its import (`imported_at`; for one imported before, the upgrade), never from when it was
# recorded; `removed_at` says when its audio went, `voice_alerted_at` that the owner heard once of one with no
# transcript. Only Telegram's own voice formats imported from the old Klepa are voice notes: any other imported audio is
# a recording, kept for good.
SCHEMA_V43 = (
    "ALTER TABLE evidence ADD COLUMN imported_at REAL",
    "ALTER TABLE evidence ADD COLUMN removed_at REAL",
    "ALTER TABLE evidence ADD COLUMN voice_alerted_at REAL",
    "UPDATE evidence SET imported_at = (julianday('now') - 2440587.5) * 86400.0 WHERE channel = 'vault'",
    "UPDATE evidence SET kind = 'audio' WHERE channel = 'vault' AND kind = 'voice' AND NOT (LOWER(original_name) "
    "LIKE '%.ogg' OR LOWER(original_name) LIKE '%.oga' OR LOWER(original_name) LIKE '%.opus')",
)
VOICE_SUFFIXES = (".ogg", ".oga", ".opus")


def _v43(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V43:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (43)")


# #494: each member's stand-in index, stored once and never reused (host/standins.py), and every last name and username
# a member was ever read with, so text stored under an old one still masks and unmasks
SCHEMA_V44: tuple[str, ...] = (
    """CREATE TABLE member_mask (
        person_id TEXT PRIMARY KEY,
        k INTEGER NOT NULL UNIQUE,
        assigned_at REAL NOT NULL,
        retired_at REAL)""",  # never used: whatever a member who left had stays (#703)
    """CREATE TABLE member_mask_form (
        person_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('last_name', 'username')),
        form TEXT NOT NULL,
        seen_at REAL NOT NULL,
        PRIMARY KEY (person_id, kind, form))""",
)


def _v44(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V44:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (44)")


# #576: each night moment Core told the model to ask a person about, with the message whose turn asked it, so a yes
# after a restart (an upgrade) still answers it (reminders.py night_question)
SCHEMA_V45: tuple[str, ...] = (
    """CREATE TABLE night_question (
        person_id TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        moment TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        asked_at REAL NOT NULL,
        PRIMARY KEY (person_id, chat_id, moment))""",
)


def _v45(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V45:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (45)")


# Bills and summaries (design 2026-12-21, PR 1): what an item is (`kind`, Core's, never shown as a choice), whether a
# bill is nudged each morning (`nudge`, set from PR 2b on), one row per rule cycle of a repeating `due` item
# (`due_period`, periods.py; for an item not nudged it only mirrors `item_done`), a document's filing turn (`filing`,
# PR 2a), and the summary's period (a month's summary from PR 3), which joins the send log's key.
SCHEMA_V46: tuple[str, ...] = (
    "ALTER TABLE item ADD COLUMN kind TEXT NOT NULL DEFAULT 'due' CHECK (kind IN ('event', 'due', 'task'))",
    "ALTER TABLE item ADD COLUMN nudge INTEGER NOT NULL DEFAULT 0 CHECK (nudge IN (0, 1))",
    """CREATE TABLE due_period (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL REFERENCES item(id),
        cycle TEXT NOT NULL,
        due_on TEXT NOT NULL,
        label TEXT,
        state TEXT NOT NULL CHECK (state IN ('open', 'done', 'dropped', 'lapsed')),
        made_by TEXT NOT NULL CHECK (made_by IN ('rule', 'filing')),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE (item_id, cycle))""",
    "CREATE INDEX due_period_open ON due_period(state, due_on) WHERE state = 'open'",
    """CREATE TABLE filing (
        extraction_id INTEGER PRIMARY KEY REFERENCES extraction(id),
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        fresh INTEGER NOT NULL CHECK (fresh IN (0, 1)),
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        host_message_id INTEGER,
        error TEXT,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL)""",
    """CREATE TABLE week_summary_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        period TEXT NOT NULL DEFAULT 'week' CHECK (period IN ('week', 'month')),
        week_start TEXT NOT NULL,
        items TEXT NOT NULL,
        template TEXT NOT NULL,
        text TEXT,
        state TEXT NOT NULL
            CHECK (state IN ('queued', 'running', 'written', 'failed', 'cancelled', 'sent', 'dropped')),
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        sent_at REAL,
        error TEXT,
        UNIQUE (person_id, period, week_start))""",
    "INSERT INTO week_summary_new(id, person_id, period, week_start, items, template, text, state, host_message_id, "
    "attempts, uncounted, not_before, queued_at, started_at, ended_at, sent_at, error) SELECT id, person_id, 'week', "
    "week_start, items, template, text, state, host_message_id, attempts, uncounted, not_before, queued_at, "
    "started_at, ended_at, sent_at, error FROM week_summary",
    "DROP TABLE week_summary",
    "ALTER TABLE week_summary_new RENAME TO week_summary",
)


# Bills PR 2a: the deadline digest, its offers and what it considered go (a document is filed instead), child first.
SCHEMA_V47: tuple[str, ...] = (
    "DROP TABLE deadline_considered",
    "DROP TABLE deadline_offer",
    "DROP TABLE deadline_digest",
)


# Bills PR 2a: what a document's filing did (an item added, a period closed, a payment asked), the notices that tell
# the family, and the payment questions it asks; the turn's own words for its notice (`filing.said`).
SCHEMA_V48: tuple[str, ...] = (
    """CREATE TABLE filing_effect (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filing_id INTEGER NOT NULL REFERENCES filing(extraction_id),
        kind TEXT NOT NULL CHECK (kind IN ('added', 'period', 'closed', 'asked')),
        item_id INTEGER NOT NULL REFERENCES item(id),
        row_id INTEGER REFERENCES due_period(id),
        line TEXT,
        created_at REAL NOT NULL)""",
    "CREATE INDEX filing_effect_filing ON filing_effect(filing_id)",
    "ALTER TABLE filing ADD COLUMN said TEXT",
    """CREATE TABLE filing_notice (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        mode TEXT NOT NULL CHECK (mode IN ('fresh', 'catchup')),
        effects TEXT NOT NULL,
        outbound_key TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN ('queued', 'sent')),
        created_at REAL NOT NULL,
        sent_at REAL)""",
    "CREATE INDEX filing_notice_queued ON filing_notice(state, person_id) WHERE state = 'queued'",
    """CREATE TABLE payment_question (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filing_id INTEGER NOT NULL REFERENCES filing(extraction_id),
        item_id INTEGER NOT NULL REFERENCES item(id),
        row_id INTEGER NOT NULL REFERENCES due_period(id),
        person_id TEXT NOT NULL REFERENCES member(person_id),
        question TEXT NOT NULL,
        outbound_key TEXT UNIQUE,
        state TEXT NOT NULL CHECK (state IN ('pending', 'asked', 'yes', 'no', 'lapsed')),
        created_at REAL NOT NULL,
        asked_at REAL,
        answered_at REAL)""",
)


def _often(rule: str | None) -> bool:
    """A rule that comes more often than weekly: a to-do on it is a task with no real day (design R2.1)."""
    if rule is None:
        return False
    from .recurrence import Rule

    parsed = Rule.from_json(rule)
    return parsed.kind == "daily" or (parsed.kind == "days" and parsed.every < 7)


def _v46_data(conn: sqlite3.Connection) -> None:
    """The backfill of `kind`, by structure only, never by words (design R2.1), and the declined deadline offers kept
    as cancelled items, so nothing sets them again (R2.9)."""
    from .migrations.v46 import carry_declined_offers

    for row in conn.execute("SELECT id, todo, fact_key, rule FROM item").fetchall():
        if not row["todo"]:
            kind = "event"
        elif row["fact_key"] is not None:
            kind = "due"
        elif _often(row["rule"]):
            kind = "task"
        else:
            kind = "due"
        conn.execute("UPDATE item SET kind = ? WHERE id = ?", (kind, row["id"]))
    carry_declined_offers(conn)


# Bills PR 2b: a person's bill nudge of a morning, driven by the reader like a week summary, and the rows each of its
# lines stands for, so a press closes exactly those (design R3.4, R4.5).
SCHEMA_V49: tuple[str, ...] = (
    """CREATE TABLE bill_nudge (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        day TEXT NOT NULL,
        template TEXT NOT NULL,
        text TEXT,
        state TEXT NOT NULL
            CHECK (state IN ('queued', 'running', 'written', 'failed', 'cancelled', 'sent', 'dropped')),
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        sent_at REAL,
        error TEXT,
        UNIQUE (person_id, day))""",
    """CREATE TABLE bill_nudge_line (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nudge_id INTEGER NOT NULL REFERENCES bill_nudge(id),
        item_id INTEGER NOT NULL REFERENCES item(id),
        row_ids TEXT NOT NULL,
        text TEXT NOT NULL,
        UNIQUE (nudge_id, item_id))""",
)


def _v49(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V49:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (49)")


# Bills PR 3 (#598): an item the person asked to keep out of the week and month summaries; its reminders still come.
SCHEMA_V50: tuple[str, ...] = (
    "ALTER TABLE item ADD COLUMN in_summary INTEGER NOT NULL DEFAULT 1 CHECK (in_summary IN (0, 1))",
)


def _v50(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V50:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (50)")


# Web search (#63): every query Core was asked about. A refused one keeps its reason and never its words; the
# words go after 30 days, the row after 32 (host/websearch.py).
SCHEMA_V51: tuple[str, ...] = (
    """CREATE TABLE web_search_log (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        at REAL NOT NULL,
        day TEXT NOT NULL,
        run_id TEXT NOT NULL,
        tool_call_id TEXT NOT NULL,
        query TEXT,
        refused TEXT,
        UNIQUE (run_id, tool_call_id)
    )""",
    "CREATE INDEX web_search_log_day ON web_search_log(person_id, day)",
)


def _v51(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V51:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (51)")


# Modules (#635): what is installed, with its tools as the owner approved them; who has each; every call for 30 days,
# a `query`'s with its arguments, since they went to a third party (modules/store.py).
SCHEMA_V52: tuple[str, ...] = (
    """CREATE TABLE module (
        id TEXT PRIMARY KEY,
        version TEXT NOT NULL,
        title TEXT NOT NULL,
        hint TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        tools TEXT NOT NULL,
        needs TEXT NOT NULL,
        by_itself INTEGER NOT NULL,
        installed_at REAL NOT NULL
    )""",
    """CREATE TABLE module_person (
        module_id TEXT NOT NULL REFERENCES module(id),
        person_id TEXT NOT NULL REFERENCES member(person_id),
        since REAL NOT NULL,
        PRIMARY KEY (module_id, person_id)
    )""",
    """CREATE TABLE module_call (
        id INTEGER PRIMARY KEY,
        module_id TEXT NOT NULL,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        run_id TEXT NOT NULL,
        tool TEXT NOT NULL,
        args_sha256 TEXT NOT NULL,
        args TEXT,
        outcome TEXT NOT NULL,
        bytes INTEGER NOT NULL,
        at REAL NOT NULL
    )""",
    "CREATE INDEX module_call_run ON module_call(run_id)",
)


def _v52(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V52:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (52)")


# A second bill of one month (#750): a period that stands for no day of its item's rule (periods.py). Empty in the rows
# from before: the first daily work judges each by its days, once.
SCHEMA_V53: tuple[str, ...] = ("ALTER TABLE due_period ADD COLUMN extra INTEGER CHECK (extra IN (0, 1))",)


def _v53(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V53:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (53)")


# #627: what was forgotten and must leave the members' notes (forgetting.py). A row for each thing and agent; the looks
# through the notes, each part a unit of the reader; the lines that were named, kept for an undo once they went.
SCHEMA_V54: tuple[str, ...] = (
    """CREATE TABLE note_forget (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item TEXT NOT NULL,
        words TEXT,
        asker TEXT NOT NULL,
        agent TEXT NOT NULL,
        state TEXT NOT NULL
            CHECK (state IN ('waiting', 'cleaned', 'reset', 'asked', 'done', 'undone', 'failed')),
        reason TEXT,
        look_no INTEGER,
        look_n INTEGER,
        away INTEGER NOT NULL DEFAULT 0,
        restored INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        told_at REAL,
        reset_at REAL,
        created_at REAL NOT NULL,
        changed_at REAL NOT NULL)""",
    "CREATE UNIQUE INDEX note_forget_open ON note_forget(item, agent) "
    "WHERE state IN ('waiting', 'cleaned', 'reset', 'asked', 'failed')",
    """CREATE TABLE note_look (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        look_no INTEGER NOT NULL,
        agent TEXT NOT NULL,
        start_path TEXT NOT NULL,
        start_line INTEGER NOT NULL,
        given TEXT,
        named INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        error TEXT)""",
    "CREATE INDEX note_look_message ON note_look(host_message_id)",
    """CREATE TABLE note_line (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        forget_id INTEGER NOT NULL REFERENCES note_forget(id),
        look_id INTEGER NOT NULL REFERENCES note_look(id),
        path TEXT NOT NULL,
        line TEXT NOT NULL,
        nth INTEGER NOT NULL,
        equal INTEGER NOT NULL DEFAULT 0,
        removed_at REAL,
        returned_at REAL,
        unfound_at REAL,
        UNIQUE (forget_id, look_id, path, line, nth))""",
)


def _v54(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V54:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (54)")


SCHEMA_V55: tuple[str, ...] = (
    # sessions of people's chats that were deleted, until they are there again (host/forgetreset.py). `talk` is the
    # chat and its topic as OpenClaw names them, without the agent: no table holds a whole session key (#494)
    """CREATE TABLE talk_absent (
        agent TEXT NOT NULL,
        talk TEXT NOT NULL,
        since REAL NOT NULL,
        PRIMARY KEY (agent, talk))""",
)


def _v55(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V55:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (55)")


# Linking an account (#635): how a module is linked; whose next message is a secret, kept a day after the wait ended so
# that a late one is caught too; and which messages were taken as one, by id alone (modules/link.py).
SCHEMA_V56: tuple[str, ...] = (
    "ALTER TABLE module ADD COLUMN connect TEXT",
    """CREATE TABLE module_link_wait (
        person_id TEXT PRIMARY KEY REFERENCES member(person_id),
        chat_id INTEGER NOT NULL,
        module_id TEXT NOT NULL,
        plain TEXT NOT NULL,
        asks_for TEXT NOT NULL,
        since REAL NOT NULL,
        asked_at REAL NOT NULL,
        until REAL NOT NULL,
        ended_at REAL
    )""",
    """CREATE TABLE module_secret_message (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        at REAL NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    )""",
)


def _v56(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V56:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (56)")


# A filing's `changed` (#874): what it moved, and how the thing stood before and after (`change`, JSON). The ids stay,
# as the notices name them, and so does the counter: a merge deletes effects, and a new one must not take an id that
# counts as told.
SCHEMA_V57: tuple[str, ...] = (
    """CREATE TABLE filing_effect_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filing_id INTEGER NOT NULL REFERENCES filing(extraction_id),
        kind TEXT NOT NULL CHECK (kind IN ('added', 'period', 'closed', 'asked', 'changed')),
        item_id INTEGER NOT NULL REFERENCES item(id),
        row_id INTEGER REFERENCES due_period(id),
        line TEXT,
        change TEXT,
        created_at REAL NOT NULL,
        CHECK ((kind = 'changed') = (change IS NOT NULL)))""",
    "INSERT INTO filing_effect_new(id, filing_id, kind, item_id, row_id, line, created_at) "
    # one that points at nothing (none is known of) must not keep Core from starting: nothing can be told of it
    "SELECT id, filing_id, kind, item_id, (SELECT d.id FROM due_period d WHERE d.id = row_id), line, created_at "
    "FROM filing_effect WHERE filing_id IN (SELECT extraction_id FROM filing) AND item_id IN (SELECT id FROM item)",
    "DELETE FROM sqlite_sequence WHERE name = 'filing_effect_new'",
    "INSERT INTO sqlite_sequence(name, seq) SELECT 'filing_effect_new', seq FROM sqlite_sequence "
    "WHERE name = 'filing_effect'",
    "DROP TABLE filing_effect",
    "ALTER TABLE filing_effect_new RENAME TO filing_effect",
    "CREATE INDEX filing_effect_filing ON filing_effect(filing_id)",
    "CREATE INDEX filing_effect_item ON filing_effect(item_id)",
)


# #964: one hour of an item's day marked done while another of that day is open; the day itself is in `item_done`
SCHEMA_V58: tuple[str, ...] = (
    """CREATE TABLE hour_done (
        reminder_id INTEGER NOT NULL REFERENCES reminder(id),
        occurrence TEXT NOT NULL,
        done_by TEXT NOT NULL,
        done_at REAL NOT NULL,
        PRIMARY KEY (reminder_id, occurrence))""",
)


def _v58(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V58:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (58)")


# #981: which filing made a matter, whether a person changed it, and, for one that went into another, which. Those from
# before stay as they are: nothing tells for sure who made them, or that two with one record are the same thing
SCHEMA_V59: tuple[str, ...] = (
    "ALTER TABLE matter ADD COLUMN filed_in INTEGER",  # filing(extraction_id); no key: a merge of files deletes those
    "ALTER TABLE matter ADD COLUMN touched INTEGER NOT NULL DEFAULT 0 CHECK (touched IN (0, 1))",
    "ALTER TABLE matter ADD COLUMN joined_to INTEGER REFERENCES matter(id)",
    "ALTER TABLE filing ADD COLUMN told_in TEXT",  # the run that was told where a person had put its record
)


def _v59(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V59:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (59)")


# #737: who has an entry of Core's own among the modules, which has no folder, so no row in `module`; and the looks at
# the links people sent. An address stays a day; the question is never kept (links/desk.py).
SCHEMA_V60: tuple[str, ...] = (
    """CREATE TABLE module_builtin_person (
        entry_id TEXT NOT NULL,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        since REAL NOT NULL,
        PRIMARY KEY (entry_id, person_id))""",
    """CREATE TABLE link_look (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        chat_id INTEGER NOT NULL,
        host_message_id INTEGER NOT NULL REFERENCES host_message(id),
        link INTEGER NOT NULL CHECK (link BETWEEN 1 AND 3),
        address TEXT,
        question TEXT,
        created_at REAL NOT NULL,
        ended_at REAL,
        ending TEXT,
        UNIQUE (host_message_id, link))""",
    "CREATE INDEX link_look_person ON link_look(person_id, created_at)",
)


def _v60(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V60:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (60)")


# #1010: when a person last changed a thing, and when the newest paper that gave its day, time or reminders came: a
# paper older than either changes none of it by itself. Of things from before nothing says who changed them last, so
# whatever may have been a person counts as one, at its last change; a reminder taken off has no time: as if just now
SCHEMA_V61: tuple[str, ...] = (
    "ALTER TABLE item ADD COLUMN person_at REAL",
    "ALTER TABLE item ADD COLUMN named_at REAL",
    "ALTER TABLE item ADD COLUMN paper_at REAL",
    "UPDATE item SET person_at = updated_at, named_at = updated_at "
    "WHERE source <> 'document' OR updated_at <> created_at",
    # a document's own reminders come in the same call as the thing; one set later was a person's press
    "UPDATE item SET person_at = MAX(COALESCE(person_at, 0), (SELECT MAX(r.created_at) FROM reminder r "
    "WHERE r.item_id = item.id)) WHERE EXISTS (SELECT 1 FROM reminder r WHERE r.item_id = item.id "
    "AND r.created_at > item.updated_at + 60)",
    # not a bill's: its own went when it became one, whoever made it so
    "UPDATE item SET person_at = unixepoch('now') WHERE state = 'open' AND nudge = 0 "
    "AND EXISTS (SELECT 1 FROM reminder r WHERE r.item_id = item.id AND r.state = 'cancelled')",
    "UPDATE item SET paper_at = (SELECT MAX(unixepoch(e.received_at)) FROM filing_effect x "
    "JOIN filing f ON f.extraction_id = x.filing_id JOIN evidence e ON e.id = f.evidence_id "
    "WHERE x.item_id = item.id AND x.kind IN ('added', 'period', 'changed'))",
)


def _v61(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V61:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (61)")


# #1034: which facts Core put into one person's space by itself; the others there they asked to keep. Of one from before
# nothing says it, so it counts as asked for.
SCHEMA_V62: tuple[str, ...] = ("ALTER TABLE fact ADD COLUMN by_core INTEGER NOT NULL DEFAULT 0",)


# #1104: what a person keeps from the others, and each way it was said (keeping.py). `fact_key` and the words may be
# missing: of what a restore lost, and of a message only a matter was made of. What stands is read from the facts: what
# a person asked to keep, and what they had forgotten; one hidden without their word is open if the family has it.
SCHEMA_V64: tuple[str, ...] = (
    """CREATE TABLE keeping (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL,
        fact_key TEXT,
        since REAL NOT NULL,
        forgotten_at REAL,
        until REAL,
        UNIQUE (person_id, fact_key))""",
    """CREATE TABLE keeping_said (
        id TEXT PRIMARY KEY,
        keeping_id INTEGER NOT NULL REFERENCES keeping(id),
        statement TEXT,
        quote TEXT,
        field_kind TEXT,
        field_value TEXT,
        repeat TEXT,
        evidence_id TEXT,
        page INTEGER,
        chat_id INTEGER,
        message_id INTEGER,
        at REAL NOT NULL)""",
    "CREATE INDEX keeping_said_keeping ON keeping_said(keeping_id)",
    "CREATE INDEX keeping_said_record ON keeping_said(evidence_id) WHERE evidence_id IS NOT NULL",
    "CREATE INDEX keeping_said_message ON keeping_said(chat_id, message_id) WHERE message_id IS NOT NULL",
    """INSERT INTO keeping(person_id, fact_key, since, forgotten_at, until)
    SELECT substr(now.space_id, 10), now.key, (SELECT MIN(f.created_at) FROM fact f WHERE f.key = now.key),
        CASE WHEN now.status = 'hidden' AND j.action = 'hide' THEN COALESCE(CAST(strftime('%s', j.at) AS REAL), 0) END,
        CASE WHEN now.status = 'hidden' AND COALESCE(j.action, '') != 'hide' AND EXISTS (
            SELECT 1 FROM fact s WHERE s.space_id = 'shared' AND s.superseded_by IS NULL AND s.status != 'hidden'
            AND (s.statement = now.statement OR (s.field_kind = now.field_kind AND s.field_value = now.field_value))
        ) THEN now.created_at END
    FROM fact now LEFT JOIN privacy_journal j ON j.seq = (
        SELECT MAX(seq) FROM privacy_journal WHERE item = 'fact:' || now.key)
    WHERE now.space_id LIKE 'personal:%' AND now.superseded_by IS NULL
        AND (now.by_core = 0 OR (now.status = 'hidden' AND j.action = 'hide'))
        AND EXISTS (SELECT 1 FROM fact f LEFT JOIN evidence e ON e.id = f.source_evidence_id
            WHERE f.key = now.key AND f.space_id = now.space_id AND f.migrated_from IS NULL
            AND (f.source_kind = 'message' OR ((e.space_id = 'shared' OR e.kind = 'voice')
                AND (e.kind = 'voice' OR now.status = 'hidden'
                    OR NOT EXISTS (SELECT 1 FROM extraction_fact n WHERE n.fact_key = f.key AND n.created = 1)))))""",
    """INSERT INTO keeping_said(id, keeping_id, statement, quote, field_kind, field_value, repeat, evidence_id, page,
        chat_id, message_id, at)
    SELECT f.key || '-' || f.version, k.id, f.statement, f.quote, f.field_kind, f.field_value, f.repeat,
        f.source_evidence_id, f.source_page, f.source_chat_id, f.source_message_id, f.created_at
    FROM keeping k JOIN fact f ON f.key = k.fact_key AND f.space_id = 'personal:' || k.person_id
    WHERE f.migrated_from IS NULL AND (f.source_kind = 'message' OR k.forgotten_at IS NOT NULL
        OR EXISTS (SELECT 1 FROM evidence e WHERE e.id = f.source_evidence_id AND e.kind = 'voice')
        OR NOT EXISTS (SELECT 1 FROM extraction_fact n WHERE n.fact_key = f.key AND n.created = 1))
    ORDER BY f.id""",
)


# #986: a paper kept out of a person's mail, what the mail said of it, and until when it waits for whose it is; and what
# this person answered for a sender the mail service vouches for, and a kind of paper.
SCHEMA_V65: tuple[str, ...] = (
    """CREATE TABLE mail_paper (
        evidence_id TEXT PRIMARY KEY REFERENCES evidence(id),
        person_id TEXT NOT NULL REFERENCES member(person_id),
        sender TEXT,
        shown TEXT NOT NULL,
        subject TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('bill', 'receipt', 'ticket', 'contract', 'certificate', 'other')),
        created_at REAL NOT NULL,
        asked_at REAL,
        settled_at REAL)""",
    "CREATE INDEX mail_paper_waiting ON mail_paper(person_id) WHERE settled_at IS NULL",
    """CREATE TABLE mail_answer (
        person_id TEXT NOT NULL REFERENCES member(person_id),
        sender TEXT NOT NULL,
        kind TEXT NOT NULL,
        shared INTEGER NOT NULL CHECK (shared IN (0, 1)),
        at REAL NOT NULL,
        PRIMARY KEY (person_id, sender, kind))""",
)


def _v65(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V65:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (65)")


# #1173, #1174: the accounts of a person in a module, by number; a number that worked once is not used again. Nothing of
# what was linked stands here. `upto`: up to where the person was told what is new; `pending`: a call that told more,
# which counts once an answer of its run has reached them.
SCHEMA_V66: tuple[str, ...] = (
    """CREATE TABLE module_account (
        module_id TEXT NOT NULL,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        number INTEGER NOT NULL,
        since REAL NOT NULL,
        gone_at REAL,
        upto TEXT,
        told_at REAL,
        pending_upto TEXT,
        pending_at REAL,
        pending_run TEXT,
        PRIMARY KEY (module_id, person_id, number))""",
)


def _v66(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V66:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (66)")


# #986: a bill out of a mail. `sum` and `due_on`: as the model named them; `payees`: the accounts read when the question
# was built, NULL when there was no text yet; `accepted_at`: they said that it is theirs, or its series is; `held_at`:
# its filing found something to pay in it; `again_at`: asked once more; `refused_at`: "not mine", gone for good a day
# later, with the record's state before for the way back. `mail_payee`: accounts of bills they pressed "yes" for.
SCHEMA_V69: tuple[str, ...] = (
    *(
        f"ALTER TABLE mail_paper ADD COLUMN {column}"
        for column in (
            "sum TEXT",
            "due_on TEXT",
            "payees TEXT",
            "accepted_at REAL",
            "held_at REAL",
            "again_at REAL",
            "refused_at REAL",
            "state_before TEXT",
        )
    ),
    """CREATE TABLE mail_payee (
        person_id TEXT NOT NULL REFERENCES member(person_id),
        sender TEXT NOT NULL,
        account TEXT NOT NULL,
        shared INTEGER NOT NULL CHECK (shared IN (0, 1)),
        at REAL NOT NULL,
        PRIMARY KEY (person_id, sender, account))""",
    """CREATE TABLE mail_muted (
        person_id TEXT NOT NULL REFERENCES member(person_id),
        sender TEXT NOT NULL,
        at REAL NOT NULL,
        PRIMARY KEY (person_id, sender))""",
)


def _v69(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V69:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (69)")


def _v64(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V64:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (64)")


# #1153: when the words of a plan or a reminder were last given, where that is not when it was made: what was forgotten
# since is not said by it any more
SCHEMA_V68: tuple[str, ...] = (
    "ALTER TABLE item ADD COLUMN text_at REAL",
    "ALTER TABLE reminder ADD COLUMN text_at REAL",
)


def _v68(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V68:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (68)")


# #1209: a wish for the week's or month's summary ("no training in it") is a habit of a kind of its own
SCHEMA_V70: tuple[str, ...] = (
    """CREATE TABLE habit_v70 (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL,
        kind TEXT NOT NULL
            CHECK (kind IN ('language', 'length', 'format', 'naming', 'tone', 'reminding', 'summary')),
        value TEXT NOT NULL,
        quote TEXT NOT NULL,
        source_chat_id INTEGER NOT NULL,
        source_message_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'hidden')),
        superseded_by INTEGER,
        created_at REAL NOT NULL,
        migrated_from TEXT)""",
    "INSERT INTO habit_v70 SELECT * FROM habit",
    "DROP TABLE habit",
    "ALTER TABLE habit_v70 RENAME TO habit",
    "CREATE INDEX habit_person ON habit(person_id, status)",
    # until now the tool did not say what `in_summary` is for, and the model made lone reminders ("on the 28th buy X")
    # with it off, unasked; nothing tells such a 0 from a person's word, so these come back, and who meant it says it
    # again. `json_valid`: a broken rule leaves its item as it is
    "UPDATE item SET in_summary = 1 WHERE in_summary = 0 AND state = 'open' AND kind = 'task' AND todo = 1 "
    "AND source = 'person' AND on_date IS NOT NULL "
    "AND (rule IS NULL OR (json_valid(rule) AND json_extract(rule, '$.kind') = 'once'))",
)


def _v70(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V70:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (70)")


# #1241: a thing kept out of one member's summaries, or told in them though it is kept out of everybody's
# (`item.in_summary`), and by whose word (whose_summaries.py)
SCHEMA_V71: tuple[str, ...] = (
    """CREATE TABLE item_summary (
        item_id INTEGER NOT NULL REFERENCES item(id),
        person_id TEXT NOT NULL,
        told INTEGER NOT NULL CHECK (told IN (0, 1)),
        by_person TEXT NOT NULL,
        at REAL NOT NULL,
        PRIMARY KEY (item_id, person_id))""",
)


def _v71(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V71:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (71)")


# #1148: what is new after an upgrade: the versions whose news this install is done with (before #1267 the numbers of
# pull requests), and the unit of the owner's reader that tells of the others, one for each upgrade (`kept_at`: when it
# ended)
SCHEMA_V72: tuple[str, ...] = (
    "CREATE TABLE news_told (name TEXT PRIMARY KEY, at REAL NOT NULL)",
    """CREATE TABLE news_unit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kept_at REAL NOT NULL UNIQUE,
        lines TEXT NOT NULL,
        text TEXT,
        state TEXT NOT NULL
            CHECK (state IN ('queued', 'running', 'written', 'nothing', 'failed', 'cancelled')),
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        error TEXT)""",
)


def _v72(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V72:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (72)")


# #1255: a member's reaction under a message of Klepa's, and which Telegram message each answer became; no words
SCHEMA_V73: tuple[str, ...] = (
    """CREATE TABLE reaction (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        person_id TEXT NOT NULL,
        emoji TEXT NOT NULL,
        sense TEXT NOT NULL CHECK (sense IN ('good', 'bad', 'unclear')),
        kind TEXT NOT NULL CHECK (kind IN ('answer', 'find', 'reminder', 'summary')),
        about TEXT NOT NULL,
        at REAL NOT NULL,
        applied INTEGER NOT NULL DEFAULT 0,
        used INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (chat_id, message_id))""",
    "CREATE INDEX reaction_person ON reaction(person_id, kind, at)",
    """CREATE TABLE sent_answer (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        asked INTEGER NOT NULL,
        length INTEGER,
        in_parts INTEGER NOT NULL DEFAULT 0,
        at REAL NOT NULL,
        PRIMARY KEY (chat_id, message_id))""",
)


def _v73(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V73:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (73)")


SCHEMA_V74: tuple[str, ...] = (  # #1125: the pages Klepa looks at again and again because somebody asked her to
    """CREATE TABLE watch (
        id INTEGER PRIMARY KEY AUTOINCREMENT,  -- never given twice: it stands in buttons
        person_id TEXT NOT NULL REFERENCES member(person_id),
        message_id INTEGER NOT NULL,  -- the message it was asked in; their own chat, no other
        words TEXT,  -- their sentence; NULL once it is erased, as are all the other words here
        address TEXT,
        title TEXT,  -- the name of the thing, a stranger's text
        host TEXT,  -- that answered at the beginning
        what TEXT NOT NULL CHECK (what IN ('price', 'stock', 'words')),
        below REAL,  -- a price under this is what they wait for
        place TEXT,  -- JSON (watch/place.py)
        seen TEXT,  -- JSON: the marks of the lines that were judged, and the day each last stood there
        wall TEXT,  -- JSON: a page that was none of the thing, by the mark of all its lines, and what it was
        state TEXT NOT NULL CHECK (state IN ('on', 'so', 'told', 'ended', 'stopped', 'restored')),
        why TEXT,  -- of an end: day, gone, owner, forgotten, restore, again
        tell TEXT CHECK (tell IN ('so', 'unread', 'gone', 'day', 'restored')),  -- what waits to be said
        next_at REAL,
        until_at REAL NOT NULL,
        ok_at REAL NOT NULL,  -- the last look that read the page
        failed INTEGER NOT NULL DEFAULT 0,  -- looks since then that did not
        unread_told_at REAL,
        gone_on TEXT,  -- the first day it was not there
        asks_at REAL,  -- since when a judgment waits
        runs_day TEXT,
        runs INTEGER NOT NULL DEFAULT 0,
        so_at REAL,
        so TEXT,  -- JSON: what said that it is so
        tellings INTEGER NOT NULL DEFAULT 0,  -- part of the outbox's key
        restored_at REAL,  -- from then on it is named by its thing alone
        made_at REAL NOT NULL,
        ended_at REAL)""",
    "CREATE INDEX watch_due ON watch(state, next_at)",
    "CREATE INDEX watch_person ON watch(person_id, state)",
)


def _v74(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V74:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (74)")


# #1250: who said that they pay a bill of the family's; none: as Core's rule has it (`matters.bill_person`)
SCHEMA_V75: tuple[str, ...] = ("ALTER TABLE item ADD COLUMN payer TEXT",)


def _v75(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V75:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (75)")


def _v62(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V62:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (62)")


# #1031: a member's day that becomes a note: which of their own sentences were offered, as [the message's row, the
# sentence's number in it], which were named, and which of those a look took back (`gone`). Ids and counts, no words.
SCHEMA_V63: tuple[str, ...] = (
    """CREATE TABLE day_note (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id TEXT NOT NULL,
        day TEXT NOT NULL,
        phase TEXT NOT NULL DEFAULT 'pick' CHECK (phase IN ('pick', 'look')),
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        given TEXT,
        named TEXT,
        gone TEXT,
        dropped TEXT,
        lines INTEGER,
        host_message_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        uncounted INTEGER NOT NULL DEFAULT 0,
        not_before REAL NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        error TEXT,
        UNIQUE (person_id, day))""",
    "CREATE INDEX day_note_message ON day_note(host_message_id)",
)


def _v63(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V63:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (63)")


def _v57(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V57:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (57)")


def _v48(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V48:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (48)")


def _v47(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V47:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (47)")


def _v46(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V46:
            conn.execute(statement)
        _v46_data(conn)
        conn.execute("INSERT INTO schema_version(version) VALUES (46)")


# after the data moved: what moved to the item goes, so no old read survives unnoticed
SCHEMA_V31_DROP: tuple[str, ...] = (
    "DROP INDEX reminder_fact",
    "ALTER TABLE reminder DROP COLUMN fact_key",
    "ALTER TABLE reminder DROP COLUMN fact_version",
    "ALTER TABLE reminder_firing DROP COLUMN done_by",
    "ALTER TABLE reminder_firing DROP COLUMN done_at",
)


# #638: the rounds: what each looked at, asked, found and sent, for whom, when, and what a person set; rounds/store.py
# says how long it stays. `picture` goes when its round ends; `marked_*` is from when it had read a stranger's words.
# `about`, `key` and `plan` are a matter's own key ("item:12"), never its number, which each picture gives anew
SCHEMA_V67: tuple[str, ...] = (
    """CREATE TABLE round (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        slot TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued','picking','running','done','failed','skipped')),
        why TEXT,
        picture TEXT,
        near_sha TEXT,
        marked_at REAL,
        marked_step INTEGER,
        host_message_id INTEGER,
        run_id TEXT,
        calls INTEGER NOT NULL DEFAULT 0,
        outside INTEGER NOT NULL DEFAULT 0,
        requests INTEGER NOT NULL DEFAULT 0,
        bytes INTEGER NOT NULL DEFAULT 0,
        ending TEXT CHECK (ending IN ('bring','leave','look_again')),
        attempts INTEGER NOT NULL DEFAULT 0,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL,
        UNIQUE (person_id, slot))""",
    """CREATE TABLE round_matter (
        round_id INTEGER NOT NULL REFERENCES round(id),
        key TEXT NOT NULL,
        number TEXT NOT NULL,
        came TEXT NOT NULL CHECK (came IN ('shown','looked','told','left','waiting')),
        at REAL NOT NULL,
        PRIMARY KEY (round_id, key))""",
    """CREATE TABLE round_question (
        id INTEGER PRIMARY KEY,
        round_id INTEGER NOT NULL REFERENCES round(id),
        tool TEXT NOT NULL,
        about TEXT,
        words TEXT,
        state TEXT NOT NULL CHECK (state IN ('offered','asked','refused')),
        why TEXT,
        at REAL NOT NULL)""",
    """CREATE TABLE round_again (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL REFERENCES member(person_id),
        about TEXT NOT NULL,
        set_by TEXT NOT NULL CHECK (set_by IN ('klepa','person')),
        at REAL NOT NULL,
        because TEXT NOT NULL,
        questions TEXT NOT NULL,
        times INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL CHECK (state IN ('waiting','done','dropped')),
        round_id INTEGER,
        made_at REAL NOT NULL)""",
    """CREATE TABLE find (
        id INTEGER PRIMARY KEY,
        round_id INTEGER NOT NULL REFERENCES round(id),
        person_id TEXT NOT NULL,
        about TEXT NOT NULL,
        sort TEXT NOT NULL,
        text TEXT,
        until REAL,
        do TEXT,
        source TEXT,
        interest_id INTEGER,
        also TEXT,
        state TEXT NOT NULL CHECK (state IN ('waiting','sent','dropped')),
        why TEXT,
        outbox_key TEXT,
        pressed TEXT,
        made_at REAL NOT NULL,
        sent_at REAL)""",
    """CREATE TABLE taste (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('matter','sender','sort')),
        value TEXT NOT NULL,
        find_id INTEGER,
        at REAL NOT NULL,
        undone_at REAL)""",
    """CREATE TABLE round_interest (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL,
        words TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        at REAL NOT NULL,
        ended_at REAL)""",
    """CREATE TABLE round_pref (
        person_id TEXT PRIMARY KEY REFERENCES member(person_id),
        given_at REAL,
        on_since REAL,
        times TEXT NOT NULL DEFAULT '["11:00","18:00"]',
        days TEXT NOT NULL DEFAULT '[1,2,3,4,5,6,7]',
        without TEXT NOT NULL DEFAULT '[]',
        off_why TEXT CHECK (off_why IN ('word','owner','restore')),
        told_at REAL)""",
    """CREATE TABLE round_mark (
        person_id TEXT NOT NULL,
        module_id TEXT NOT NULL,
        account TEXT NOT NULL,
        newest TEXT,
        at REAL NOT NULL,
        since REAL,
        PRIMARY KEY (person_id, module_id, account))""",
    """CREATE TABLE module_seen (
        person_id TEXT NOT NULL,
        module_id TEXT NOT NULL,
        number TEXT NOT NULL,
        sender TEXT,
        seen_by TEXT NOT NULL CHECK (seen_by IN ('turn','round')),
        round_id INTEGER NOT NULL DEFAULT 0,
        at REAL NOT NULL,
        PRIMARY KEY (person_id, module_id, number, seen_by, round_id))""",
    """CREATE TABLE when_words (
        kind TEXT NOT NULL CHECK (kind IN ('note','fact')),
        ref TEXT NOT NULL,
        person_id TEXT NOT NULL,
        words TEXT,
        state TEXT NOT NULL CHECK (state IN ('waiting','words','hardly')),
        tries INTEGER NOT NULL DEFAULT 0,
        run_id INTEGER,
        at REAL NOT NULL,
        PRIMARY KEY (kind, ref, person_id))""",
    """CREATE TABLE when_run (
        id INTEGER PRIMARY KEY,
        person_id TEXT NOT NULL,
        given TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued','running','done','failed')),
        attempts INTEGER NOT NULL DEFAULT 0,
        host_message_id INTEGER,
        queued_at REAL NOT NULL,
        started_at REAL,
        ended_at REAL)""",
    """CREATE TABLE round_pick (
        round_id INTEGER NOT NULL REFERENCES round(id),
        person_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        ref TEXT NOT NULL,
        plan TEXT NOT NULL,
        plan_sha TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('waiting','told','left')),
        at REAL NOT NULL,
        PRIMARY KEY (person_id, kind, ref, plan))""",
    "CREATE INDEX round_question_round ON round_question(round_id)",
    "CREATE INDEX find_round ON find(round_id)",
    "CREATE INDEX find_person ON find(person_id, made_at)",
    "CREATE INDEX round_pick_round ON round_pick(round_id)",
)


def _v67(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        for statement in SCHEMA_V67:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (67)")


def migrate(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    current = int(conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0])
    if current < 1:
        with transaction(conn):
            for statement in SCHEMA_V1:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (1)")
        current = 1
    if current < 2:
        with transaction(conn):
            for statement in SCHEMA_V2:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (2)")
        current = 2
    if current < 3:
        with transaction(conn):
            for statement in SCHEMA_V3:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (3)")
        current = 3
    if current < 4:
        with transaction(conn):
            for statement in SCHEMA_V4:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (4)")
        current = 4
    if current < 5:
        with transaction(conn):
            for statement in SCHEMA_V5:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (5)")
        current = 5
    if current < 6:
        with transaction(conn):
            for statement in SCHEMA_V6:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (6)")
        current = 6
    if current < 7:
        with transaction(conn):
            for statement in SCHEMA_V7:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (7)")
        current = 7
    if current < 8:
        with transaction(conn):
            for statement in SCHEMA_V8:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (8)")
        current = 8
    if current < 9:
        with transaction(conn):
            for statement in SCHEMA_V9:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (9)")
        current = 9
    if current < 10:
        with transaction(conn):
            for statement in SCHEMA_V10:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (10)")
        current = 10
    if current < 11:
        conn.create_function("klepa_latin_copy", 3, latin_copy, deterministic=True)
        with transaction(conn):
            for statement in SCHEMA_V11:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (11)")
        current = 11
    if current < 12:
        from .merge import merge_all  # it indexes through search, which this module must not import at load

        with transaction(conn):
            for statement in SCHEMA_V12:
                conn.execute(statement)
            merge_all(conn)
            conn.execute("INSERT INTO schema_version(version) VALUES (12)")
        current = 12
    if current < 13:
        with transaction(conn):
            for statement in SCHEMA_V13:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (13)")
        current = 13
    if current < 14:
        with transaction(conn):
            for statement in SCHEMA_V14:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (14)")
        current = 14
    if current < 15:
        with transaction(conn):
            for statement in SCHEMA_V15:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (15)")
        current = 15
    if current < 16:
        with transaction(conn):
            for statement in SCHEMA_V16:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (16)")
        current = 16
    if current < 17:
        with transaction(conn):
            for statement in SCHEMA_V17:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (17)")
        current = 17
    if current < 18:
        with transaction(conn):
            for statement in SCHEMA_V18:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (18)")
        current = 18
    if current < 19:
        with transaction(conn):
            for statement in SCHEMA_V19:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (19)")
        current = 19
    if current < 20:
        with transaction(conn):
            for statement in SCHEMA_V20:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (20)")
        current = 20
    if current < 21:
        with transaction(conn):
            for statement in SCHEMA_V21:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (21)")
        current = 21
    if current < 22:
        with transaction(conn):
            for statement in SCHEMA_V22:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (22)")
        current = 22
    if current < 23:
        conn.execute("PRAGMA foreign_keys=OFF")  # outside a transaction, or it does nothing
        try:
            with transaction(conn):
                for statement in SCHEMA_V23:
                    conn.execute(statement)
                if conn.execute("PRAGMA foreign_key_check(evidence)").fetchall():  # the one table referencing space
                    raise sqlite3.IntegrityError("a reference broke while space was rebuilt")
                conn.execute("INSERT INTO schema_version(version) VALUES (23)")
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
        current = 23
    if current < 24:
        with transaction(conn):
            for statement in SCHEMA_V24:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (24)")
        current = 24
    if current < 25:
        with transaction(conn):
            for statement in SCHEMA_V25:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (25)")
        current = 25
    if current < 26:
        with transaction(conn):
            for statement in SCHEMA_V26:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (26)")
        current = 26
    if current < 27:
        with transaction(conn):
            for statement in SCHEMA_V27:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (27)")
        current = 27
    if current < 28:
        with transaction(conn):
            for statement in SCHEMA_V28:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (28)")
        current = 28
    if current < 29:
        with transaction(conn):
            for statement in SCHEMA_V29:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (29)")
        current = 29
    if current < 30:
        with transaction(conn):
            for statement in SCHEMA_V30:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (30)")
        current = 30
    if current < 31:
        from .migrations.v31 import migrate_reminders

        with transaction(conn):
            for statement in SCHEMA_V31:
                conn.execute(statement)
            migrate_reminders(conn)
            for statement in SCHEMA_V31_DROP:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (31)")
        current = 31
    if current < 32:
        with transaction(conn):
            for statement in SCHEMA_V32:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (32)")
        current = 32
    if current < 33:
        with transaction(conn):
            for statement in SCHEMA_V33:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (33)")
        current = 33
    if current < 34:
        with transaction(conn):
            for statement in SCHEMA_V34:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (34)")
        current = 34
    if current < 35:
        with transaction(conn):
            for statement in SCHEMA_V35:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (35)")
        current = 35
    if current < 36:
        with transaction(conn):
            for statement in SCHEMA_V36:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (36)")
        current = 36
    if current < 37:
        with transaction(conn):
            for statement in SCHEMA_V37:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (37)")
        current = 37
    if current < 38:
        with transaction(conn):
            for statement in SCHEMA_V38:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (38)")
        current = 38
    if current < 39:
        with transaction(conn):
            for statement in SCHEMA_V39:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (39)")
        current = 39
    if current < 40:
        with transaction(conn):
            for statement in SCHEMA_V40:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (40)")
        current = 40
    if current < 41:
        with transaction(conn):
            for statement in SCHEMA_V41:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version(version) VALUES (41)")
        current = 41
    if current < 42:
        _v42(conn)
        current = 42
    if current < 43:
        _v43(conn)
        current = 43
    if current < 44:
        _v44(conn)
        current = 44
    if current < 45:
        _v45(conn)
        current = 45
    if current < 46:
        _v46(conn)
        current = 46
    if current < 47:
        _v47(conn)
        current = 47
    if current < 48:
        _v48(conn)
        current = 48
    if current < 49:
        _v49(conn)
        current = 49
    if current < 50:
        _v50(conn)
        current = 50
    if current < 51:
        _v51(conn)
        current = 51
    if current < 52:
        _v52(conn)
        current = 52
    if current < 53:
        _v53(conn)
        current = 53
    if current < 54:
        _v54(conn)
        current = 54
    if current < 55:
        _v55(conn)
        current = 55
    if current < 56:
        _v56(conn)
        current = 56
    if current < 57:
        _v57(conn)
        current = 57
    if current < 58:
        _v58(conn)
        current = 58
    if current < 59:
        _v59(conn)
        current = 59
    if current < 60:
        _v60(conn)
        current = 60
    if current < 61:
        _v61(conn)
        current = 61
    if current < 62:
        _v62(conn)
        current = 62
    if current < 63:
        _v63(conn)
        current = 63
    if current < 64:
        _v64(conn)
        current = 64
    if current < 65:
        _v65(conn)
        current = 65
    if current < 66:
        _v66(conn)
        current = 66
    if current < 67:
        _v67(conn)
        current = 67
    if current < 68:
        _v68(conn)
        current = 68
    if current < 69:
        _v69(conn)
        current = 69
    if current < 70:
        _v70(conn)
        current = 70
    if current < 71:
        _v71(conn)
        current = 71
    if current < 72:
        _v72(conn)
        current = 72
    if current < 73:
        _v73(conn)
        current = 73
    if current < 74:
        _v74(conn)
        current = 74
    if current < 75:
        _v75(conn)
        current = 75
    return current


def seed(conn: sqlite3.Connection, cfg: Config) -> None:
    """Insert members and their spaces from the config. Idempotent; a folder clash fails loudly."""
    with transaction(conn):
        for m in cfg.members:
            conn.execute(
                "INSERT INTO member(person_id, telegram_id, name, role) VALUES (?,?,?,?) "
                "ON CONFLICT(person_id) DO UPDATE SET telegram_id=excluded.telegram_id, "
                "name=excluded.name, role=excluded.role",
                (m.person_id, m.telegram_id, m.name, m.role),
            )
        conn.execute(
            "INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES ('shared', 'shared', NULL, ?) "
            "ON CONFLICT(space_id) DO NOTHING",
            (sanitize_original_name(cfg.shared_folder),),
        )
        for m in cfg.members:
            conn.execute(
                "INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES (?, 'personal', ?, ?) "
                "ON CONFLICT(space_id) DO NOTHING",
                (f"personal:{m.person_id}", m.person_id, sanitize_original_name(m.name)),
            )
        conn.execute(  # the daily full path's (stage 4c): in nobody's list of spaces, never copied
            "INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES ('test', 'test', NULL, '_test') "
            "ON CONFLICT(space_id) DO NOTHING"
        )
        now = time.time()
        for m in cfg.members:  # each member is an entity of the shared space (stage 3a)
            conn.execute(
                "INSERT INTO entity(id, space_id, type, name, person_id, created_at, updated_at) "
                "VALUES (?, 'shared', 'person', ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name",
                (f"person:{m.person_id}", m.name, m.person_id, now, now),
            )


def owner_service_chat(conn: sqlite3.Connection, cfg: Config) -> int | None:
    """The owner's private chat with the service bot, once bound: the config's owner, never a stored role, which stays
    on the row of one who is the owner no more (#710). A private chat's id is the person's Telegram id, so a binding
    from before another person took over the same person_id does not count either."""
    owner = next(member for member in cfg.members if member.role == "owner")
    row = conn.execute(
        "SELECT chat_id FROM service_binding WHERE person_id = ? AND chat_id = ?", (owner.person_id, owner.telegram_id)
    ).fetchone()
    return None if row is None else int(row[0])
