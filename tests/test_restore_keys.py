"""#1131: an install has a key for the adapter and another for the snapshots, and the tests of a restore had one for
both: the running Klepa signed its privacy journal with the wrong one, and no test saw it. Here the keys are the
install's own, made by the code that makes them there, and the running host writes the journal."""

import asyncio
from types import SimpleNamespace

import pytest

from channelcore import channel_run_until, model_turns
from helpers import BASE_CONFIG, OWNER, channel_host, query, record, sent_texts
from klepa_core import app, botapi, db, keeping
from klepa_core.alerts import Alerts
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.journal import InboundJournal
from klepa_core.keys import load_key
from klepa_core.knowledge import RecordSource, Said
from klepa_core.privacy import PrivacyJournal, mirror_pending
from klepa_core.restore import run_cli
from klepa_core.snapshot import Snapshotter
from test_restore import T0, dialogue, fact, forgotten, status, written


@pytest.fixture
def running(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    botapi.set_mode(conn, "local", "use")
    events, journal = EventLog(conn), InboundJournal(tmp_path / "journal.db")
    alerts = Alerts(conn, None, events, cfg)
    parts = app._host(cfg, conn, journal, None, Outbox(conn, None, events), alerts, events, "1:a", None, frozenset)
    tools = parts.tools
    yield SimpleNamespace(cfg=cfg, conn=conn, knowledge=tools.knowledge, forgetting=tools.forgetting)
    journal.close()
    conn.close()


def restored(running, folder, answers):
    """The dialogue of `klepa restore`, with the head the owner reads from the card."""
    cfg, conn = running.cfg, running.conn
    mirror_pending(cfg.core_db_path, load_key(cfg.signing_key_path), cfg.documents_dir)
    head = conn.execute("SELECT seq, hash FROM privacy_journal ORDER BY seq DESC LIMIT 1").fetchone()
    conn.close()
    ask, said = dialogue(["1", f"{head['seq']} {head['hash'][:8]}", *answers])
    code = run_cli(cfg, load_key(cfg.signing_key_path), folder, ask=ask, say=said.append, agent_loaded=lambda: False,
                   now=T0 + 3600)  # fmt: skip
    return code, said


def test_the_install_has_two_keys(running):
    same = load_key(running.cfg.signing_key_path) == load_key(running.cfg.adapter_key_path)
    assert not same


def test_what_was_forgotten_after_the_snapshot_stays_forgotten_after_a_restore(running):
    """As in the Mac's terminal, and without the rollback word: nothing about the journal is to be asked."""
    cfg = running.cfg
    forgotten, back = fact(running, "ev1", "07.11.2026"), fact(running, "ev2", "08.11.2026")
    snapshots = Snapshotter(cfg, load_key(cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    for key in (forgotten, back):
        running.knowledge.forget(["shared"], "owner", f"fact:{key}")
    running.knowledge.restore(["shared"], "owner", f"fact:{back}")
    assert mirror_pending(cfg.core_db_path, load_key(cfg.signing_key_path), cfg.documents_dir) == 3
    code, said = restored(running, folder, ["yes"])
    assert code == 0, said
    after = db.connect(cfg.core_db_path)
    assert (status(after, forgotten), status(after, back)) == ("hidden", "extracted")
    after.close()


def test_a_line_forgotten_after_the_snapshot_does_not_come_back_into_the_notes(running):
    """#1031 with #1131: the journal has the line's print by its own key, and the restore looks for it by the same."""
    cfg = running.cfg
    agent = f"m{running.conn.execute("SELECT k FROM member_mask WHERE person_id = 'owner'").fetchone()[0]}"
    tiles, sofa = '- 14:10 "We take the green tiles."\n', '- 14:12 "The sofa is broken."\n'
    note = written(running, f"# 2026-12-25\n{tiles}{sofa}", agent)
    snapshots = Snapshotter(cfg, load_key(cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    running.forgetting.held = lambda: False  # no talk is going
    forgotten(running, running.forgetting, "green tiles")
    assert note.read_text() == f"# 2026-12-25\n{sofa}"
    note.unlink()  # as on a new Mac: the notes come out of the snapshot, the line with them
    code, said = restored(running, folder, ["yes"])
    assert code == 0, said
    assert note.read_text() == f"# 2026-12-25\n{sofa}"


def old_entry(running, item="fact:k1", action="hide"):
    """As the running Klepa signed until #1131."""
    with db.transaction(running.conn):
        PrivacyJournal(running.conn, load_key(running.cfg.adapter_key_path)).record(action, item, "shared", "owner")


def backups_of(running, snapshots):
    class Folder:
        async def call(self, work, timeout=None):
            return work()

    class Quiet:
        def __getattr__(self, name):
            return lambda *args, **more: None

    return app.Backups(snapshots, Folder(), Quiet(), EventLog(running.conn))


def taken(running):
    """The newest one's number: of one day only the last stays."""
    return running.conn.execute("SELECT COALESCE(MAX(generation), 0) FROM snapshot").fetchone()[0]


async def test_core_takes_a_snapshot_by_itself_when_a_restore_would_not_take_an_entry(running):
    """And only then, and once: the snapshot has what the entry says."""
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    backups = backups_of(running, snapshots)
    await backups.at_start()
    assert taken(running) == 0  # an empty journal needs none
    running.knowledge.forget(["shared"], "owner", f"fact:{fact(running, 'ev1', '07.11.2026')}")
    await backups.at_start()
    assert taken(running) == 0  # nor one with the right key
    old_entry(running)
    for _ in range(2):  # each start
        await backups.at_start()
        assert taken(running) == 1
    old_entry(running)
    await backups.at_start()
    assert taken(running) == 2


async def test_the_running_core_looks_at_its_start(running):
    old_entry(running)
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    stop = asyncio.Event()
    loop = asyncio.create_task(backups_of(running, snapshots).copy_forever(stop))
    for _ in range(500):
        if taken(running):
            break
        await asyncio.sleep(0.01)
    stop.set()
    await loop
    assert taken(running) == 1


async def test_a_snapshot_that_failed_is_taken_again(running, monkeypatch):
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    backups, take = backups_of(running, snapshots), snapshots.take
    old_entry(running)

    def full():
        raise OSError("disk full")

    monkeypatch.setattr(snapshots, "take", full)
    await backups.at_start()
    assert taken(running) == 0
    monkeypatch.setattr(snapshots, "take", take)
    await backups.retry()
    assert taken(running) == 1


def test_after_the_update_and_a_snapshot_a_restore_needs_none_of_the_old_entries(running):
    cfg = running.cfg
    old_entry(running, "fact:gone")
    snapshots = Snapshotter(cfg, load_key(cfg.signing_key_path), clock=lambda: T0)
    key = fact(running, "ev1", "07.11.2026")
    folder = snapshots.root / snapshots.take().name
    running.knowledge.forget(["shared"], "owner", f"fact:{key}")
    code, said = restored(running, folder, ["yes"])
    assert code == 0, said
    after = db.connect(cfg.core_db_path)
    assert status(after, key) == "hidden"
    after.close()


def test_the_restore_says_what_it_does_not_take_over(running):
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    for item in ("fact:k1", "fact:k2", "habit:3", "record:ev1"):
        old_entry(running, item)
    old_entry(running, "fact:k9", "unhide")
    running.knowledge.forget(["shared"], "owner", f"fact:{fact(running, 'ev1', '07.11.2026')}")  # the right key
    code, said = restored(running, folder, [""])
    assert code == 1
    [line] = [line for line in said if line.startswith("Not taken over")]
    assert "2 forgotten facts, 1 forgotten habit, 1 recording made private" in line
    assert "may be back" in line


def test_it_warns_once_and_only_of_what_may_be_back(running):
    """Shown again since, or hidden once more under the right key: that is nothing to warn of."""
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    for item, action in (("fact:a", "hide"), ("fact:a", "unhide"), ("fact:b", "hide"), ("fact:c", "hide"),
                         ("fact:c", "unhide"), ("fact:c", "hide")):  # fmt: skip
        old_entry(running, item, action)
    with db.transaction(running.conn):
        running.knowledge.journal.record("hide", "fact:b", "shared", "owner")
    _, said = restored(running, folder, [""])
    [line] = [line for line in said if line.startswith("Not taken over")]
    assert ": 1 forgotten fact. " in line


def test_what_was_kept_of_a_letter_after_the_snapshot_is_kept_after_a_restore(running):
    """#1120, as on an install: the host's journal, two keys, the whole dialogue."""
    record(running.conn, "ev-letter", chat_id=OWNER, message_id=79, kind="file")
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    with db.transaction(running.conn):
        said = Said("Nora has an operation", "Your operation is near")
        running.knowledge._keep("owner", "k1", said, RecordSource("ev-letter", 1, "Your operation is near"))
    code, said = restored(running, folder, ["yes"])
    assert code == 0, said
    after = db.connect(running.cfg.core_db_path)
    assert keeping.wordless(after, ["ev-letter"], but="member")
    assert not keeping.wordless(after, ["ev-letter"], but="owner")
    after.close()


def test_a_kept_thing_not_taken_over_is_named_too(running):
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    for item in ("keep:a", "keep:b"):
        old_entry(running, item)
    _, said = restored(running, folder, [""])
    assert any("2 things kept from the others." in line for line in said)


def test_the_newest_good_snapshot_is_asked_what_it_has(running):
    """Not the oldest that is still there, and not one that failed its check."""
    now = [T0]
    snapshots = Snapshotter(running.cfg, load_key(running.cfg.signing_key_path), clock=lambda: now[0])
    snapshots.take()
    old_entry(running)
    now[0] += 86400
    snapshots.take()
    assert not snapshots.owed()
    running.conn.execute("UPDATE snapshot SET integrity = 'failed' WHERE generation = 2")
    assert snapshots.owed()


async def test_core_says_at_its_start_what_is_lost_and_writes_down_what_is_kept(fake_tg, channel_config, monkeypatch):
    """The whole of Core: one keeping as a migration leaves it, not in the journal yet, and one as a restore does."""
    cfg = channel_config()
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    for number, name in enumerate(("lease", "clinic"), 1):
        record(conn, name, chat_id=OWNER, message_id=number, kind="file")
        conn.execute("UPDATE evidence SET original_name = ? WHERE id = ?", (f"{name}.pdf", name))
        conn.execute("INSERT INTO keeping(id, person_id, since) VALUES (?, 'owner', 1)", (number,))
        words = "a word" if name == "lease" else None
        conn.execute(
            "INSERT INTO keeping_said(id, keeping_id, statement, quote, evidence_id, at) VALUES (?, ?, ?, ?, ?, 1)",
            (name, number, words, words, name),
        )
    conn.close()

    def told():
        return [text for text in sent_texts(fake_tg) if "clinic.pdf" in text]

    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(told()))
    fake_tg.add_text(OWNER, "hello")  # the next start says nothing again
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    [text] = told()
    assert "lease.pdf" not in text
    found = query(cfg, "SELECT item, action FROM privacy_journal ORDER BY item")
    assert [tuple(row) for row in found] == [("keep:clinic", "hide"), ("keep:lease", "hide")]
