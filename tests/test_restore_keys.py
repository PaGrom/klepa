"""#1131: an install has a key for the adapter and another for the snapshots, and the tests of a restore had one for
both: the running Klepa signed its privacy journal with the wrong one, and no test saw it. Here the keys are the
install's own, made by the code that makes them there, and the running host writes the journal."""

from types import SimpleNamespace

import pytest

from helpers import BASE_CONFIG, channel_host
from klepa_core import app, botapi, db
from klepa_core.alerts import Alerts
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.journal import InboundJournal
from klepa_core.keys import load_key
from klepa_core.privacy import mirror_pending
from klepa_core.restore import run_cli
from klepa_core.snapshot import Snapshotter
from test_restore import T0, dialogue, fact, status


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
    yield SimpleNamespace(cfg=cfg, conn=conn, knowledge=parts.tools.knowledge)
    journal.close()
    conn.close()


def test_the_install_has_two_keys(running):
    same = load_key(running.cfg.signing_key_path) == load_key(running.cfg.adapter_key_path)
    assert not same


def test_what_was_forgotten_after_the_snapshot_stays_forgotten_after_a_restore(running):
    """As in the Mac's terminal, and without the rollback word: nothing about the journal is to be asked."""
    cfg, conn = running.cfg, running.conn
    forgotten, back = fact(running, "ev1", "07.11.2026"), fact(running, "ev2", "08.11.2026")
    snapshots = Snapshotter(cfg, load_key(cfg.signing_key_path), clock=lambda: T0)
    folder = snapshots.root / snapshots.take().name
    for key in (forgotten, back):
        running.knowledge.forget(["shared"], "owner", f"fact:{key}")
    running.knowledge.restore(["shared"], "owner", f"fact:{back}")
    assert mirror_pending(cfg.core_db_path, load_key(cfg.signing_key_path), cfg.documents_dir) == 3
    head = conn.execute("SELECT seq, hash FROM privacy_journal ORDER BY seq DESC LIMIT 1").fetchone()
    conn.close()
    ask, said = dialogue(["1", f"{head['seq']} {head['hash'][:8]}", "yes"])
    code = run_cli(
        cfg, load_key(cfg.signing_key_path), folder, ask=ask, say=said.append, agent_loaded=lambda: False, now=T0 + 3600
    )
    assert code == 0, said  # apart: a failing line would print the key
    restored = db.connect(cfg.core_db_path)
    assert (status(restored, forgotten), status(restored, back)) == ("hidden", "extracted")
    restored.close()
