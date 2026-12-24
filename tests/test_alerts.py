import errno
import json

import pytest

from helpers import OWNER
from klepa_core import db
from klepa_core.alerts import Alerts
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox


@pytest.fixture
def setup(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    events = EventLog(conn)
    now = [1000.0]
    outbox = Outbox(conn, None, events, bot="service")
    return cfg, conn, events, outbox, now


def bind(conn):
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))


def queued(conn):
    return [
        (row["chat_id"], json.loads(row["payload"])["text"])
        for row in conn.execute("SELECT chat_id, payload FROM outbound WHERE bot='service' ORDER BY id")
    ]


def test_before_the_bot_is_bound_alerts_are_logged_and_not_muted(setup):
    cfg, conn, events, outbox, now = setup
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0])
    assert alerts.raise_("restarted") is False
    assert alerts.raise_("restarted") is False
    assert queued(conn) == []
    assert events.kinds().count("alert_unsent") == 1  # logged once per period
    bind(conn)  # the owner binds the bot a minute later
    now[0] += 60
    assert alerts.raise_("restarted") is True


def test_one_alert_per_class_per_period(setup):
    cfg, conn, events, outbox, now = setup
    bind(conn)
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0])
    assert alerts.raise_("channel_dead", error="Unauthorized") is True
    assert alerts.raise_("channel_dead", error="Unauthorized") is False
    assert alerts.raise_("restarted") is True  # another class is not held back
    now[0] += 3601
    assert alerts.raise_("channel_dead", error="Conflict") is True
    texts = [text for chat, text in queued(conn)]
    assert all(chat == OWNER for chat, _ in queued(conn))
    assert texts[0].startswith("⚠️ Telegram refuses")
    assert "Unauthorized" in texts[0]
    assert len(texts) == 3
    assert events.kinds().count("alert_queued") == 3


def test_documents_problem_names_the_permission_when_macos_denies_access(setup):
    cfg, conn, events, outbox, now = setup
    bind(conn)
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0], documents_grace=0)
    assert alerts.documents_failed("PermissionError", errno.EPERM)
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT)
    denied, missing = (text for _, text in queued(conn))
    assert "Full Disk Access" in denied
    assert "python" in denied.lower()
    assert missing.startswith("⚠️ The documents folder is not available. Files")


def test_a_documents_problem_is_reported_only_once_it_has_lasted_the_grace_period(setup):
    cfg, conn, events, outbox, now = setup
    bind(conn)
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0], documents_grace=300)
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is False  # at login the volume mounts late
    now[0] += 200
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is False
    alerts.documents_ok()  # it mounted
    now[0] += 200
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is False  # a new problem, a new clock
    now[0] += 301
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is True
    assert len(queued(conn)) == 1


def test_unknown_alert_is_a_programming_error(setup):
    cfg, conn, events, outbox, _ = setup
    with pytest.raises(ValueError, match="unknown alert"):
        Alerts(conn, outbox, events, cfg.locale).raise_("sky_is_falling")


def test_a_folder_that_does_not_answer_points_at_a_waiting_macos_prompt(setup):
    cfg, conn, events, outbox, now = setup
    bind(conn)
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0], documents_grace=0)
    # The live run: macOS waited 13 hours for an answer, and the alert gave no hint.
    assert alerts.documents_failed("DocumentsTimeout", errno.ETIMEDOUT)
    (text,) = (text for _, text in queued(conn))
    assert text.startswith("⚠️ The documents folder does not answer. macOS")
    assert "prompt" in text
    assert "python" in text.lower()


def test_a_slow_start_is_told_plainly_and_once_an_hour():
    from klepa_core.alerts import DEFAULT_LIMITS
    from klepa_core.locale import available_locales, load_locale

    assert DEFAULT_LIMITS["host_slow"] == 3600
    for language in available_locales():
        text = load_locale(language).service_text("alert_host_slow")
        assert not set("{_") & set(text)  # no code in it (#840)


def test_every_alert_class_has_a_text_in_every_language():
    from klepa_core.alerts import DEFAULT_LIMITS
    from klepa_core.locale import SERVICE_FIELDS, available_locales, load_locale

    assert {f"alert_{name}" for name in DEFAULT_LIMITS} <= set(SERVICE_FIELDS)
    assert load_locale("en").service_text("alert_host_exited").startswith("⚠️ The host's gateway stopped by itself")
    for language in available_locales():
        locale = load_locale(language)
        for name in DEFAULT_LIMITS:
            fields = dict.fromkeys(SERVICE_FIELDS[f"alert_{name}"], "x")
            assert locale.service_text(f"alert_{name}", **fields)


def test_a_blip_long_after_a_stale_failure_waits_its_own_grace_period(setup):
    """Stage 1b's deferred minor: a failure nothing followed (no copy succeeded, none was tried) must not make a new
    blip days later alert at once."""
    cfg, conn, events, outbox, now = setup
    bind(conn)
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0], documents_grace=300)
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is False
    now[0] += 3 * 24 * 3600  # nothing to copy since: no success, no failure
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is False  # a new problem, a new clock
    assert queued(conn) == []
    now[0] += 200
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is False
    now[0] += 101
    assert alerts.documents_failed("FileNotFoundError", errno.ENOENT) is True


def test_an_alert_says_a_full_disk_in_words_and_the_log_keeps_the_code(setup):
    """Stage 1b's deferred minor: a full disk read "(OSError)"; #865: no code in what the owner reads."""
    cfg, conn, events, outbox, now = setup
    bind(conn)
    alerts = Alerts(conn, outbox, events, cfg.locale, clock=lambda: now[0], documents_grace=0)
    assert alerts.documents_failed("OSError", errno.ENOSPC) is True
    (text,) = (text for _, text in queued(conn))
    assert text.startswith("⚠️ The disk with the documents folder is full. Files")
    (logged,) = conn.execute("SELECT data FROM event_log WHERE kind = 'alert_queued'").fetchone()
    assert json.loads(logged) == {"alert": "documents_full", "error": "OSError: ENOSPC"}


def test_no_text_for_the_owner_takes_an_exceptions_name():
    """#865. A refused poll keeps its word: a revoked token and a second program are different troubles."""
    from klepa_core.locale import SERVICE_FIELDS

    assert [key for key, fields in SERVICE_FIELDS.items() if "error" in fields] == ["alert_channel_dead"]
