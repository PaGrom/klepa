"""Stage 4a: reminders Core keeps and sends itself, once per occurrence, through the family bot (spec 6.3)."""

import json
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, Clock
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.recurrence import Rule
from klepa_core.reminders import ReminderRefused, Reminders

ZONE = ZoneInfo("Europe/Berlin")  # the test config's; the clock starts on 2027-01-15 at 09:00 there


@pytest.fixture
def setup(core_db):
    cfg, conn, _ = core_db
    clock = Clock()
    outbox = Outbox(conn, None, EventLog(conn), clock=clock)
    members = {member.person_id: member for member in cfg.members}
    reminders = Reminders(
        conn, outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, EventLog(conn), clock=clock
    )
    return reminders, conn, clock, cfg


def sent(conn):
    rows = conn.execute(
        "SELECT idempotency_key, chat_id, payload, state FROM outbound WHERE idempotency_key LIKE 'reminder:%' "
        "ORDER BY id"
    ).fetchall()
    return [(row["chat_id"], json.loads(row["payload"])["text"], row["state"]) for row in rows]


def at(clock, *args):
    """Move the clock to a local moment."""
    clock.now = datetime(*args, tzinfo=ZONE).timestamp()


def make(reminders, text="pay the bill", *, rule=None, start=date(2027, 1, 15), when=time(10), creator="owner",
         recipients=("owner",), exact=True, night_ok=False, until_done=True):  # fmt: skip
    return reminders.create(
        creator=creator,
        recipients=list(recipients),
        text=text,
        rule=rule or Rule("once"),
        start=start,
        at=when,
        exact=exact,
        night_ok=night_ok,
        private=False,
        run_id=None,
        until_done=until_done,
    )


def test_a_reminder_fires_once_on_time_to_each_recipient(setup):
    reminders, conn, clock, _ = setup
    make(reminders, recipients=("owner", "member"))
    assert reminders.fire_due() == 0
    at(clock, 2027, 1, 15, 10, 0, 1)
    assert reminders.fire_due() == 1
    assert reminders.fire_due() == 0
    assert [(chat, text) for chat, text, _ in sent(conn)] == [
        (OWNER, "Reminder: pay the bill"),
        (MEMBER, "Reminder: pay the bill\nfrom Owner"),
    ]
    assert conn.execute("SELECT state FROM reminder").fetchone()[0] == "done"


def test_another_persons_reminder_is_signed_with_the_creators_name(setup):
    reminders, conn, clock, _ = setup
    make(reminders, creator="member", recipients=("owner",))
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    assert [text for _, text, _ in sent(conn)] == ["Reminder: pay the bill\nfrom Member"]


def test_a_long_sleep_sends_one_message_with_the_count(setup):
    reminders, conn, clock, _ = setup
    make(reminders, "take the pill", rule=Rule("daily"), when=time(10))
    at(clock, 2027, 1, 18, 10, 30)  # the Mac slept through three days and woke 30 minutes after the fourth
    assert reminders.fire_due() == 1
    [(_, text, _)] = sent(conn)
    assert text.startswith("Reminder: take the pill")
    assert "3" in text.split("\n", 1)[1]  # three more were missed
    at(clock, 2027, 1, 19, 10, 0, 1)
    assert reminders.fire_due() == 1


def test_a_one_off_more_than_a_day_late_is_missed_and_logged(setup):
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 16, 12, 0)
    assert reminders.fire_due() == 0
    assert sent(conn) == []
    assert conn.execute("SELECT state FROM reminder_firing").fetchone()[0] == "missed"
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'reminder_missed'").fetchone()[0] == 1


def test_a_late_one_off_says_how_late(setup):
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 12, 30)
    reminders.fire_due()
    [(_, text, _)] = sent(conn)
    assert "2:30" in text


def test_a_restart_never_fires_an_occurrence_twice(setup, core_db):
    reminders, conn, clock, cfg = setup
    make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    again = Reminders(
        conn, reminders.outbox, cfg.locale, reminders.members, ZONE, (time(23), time(8)), True, EventLog(conn),
        clock=clock,
    )  # fmt: skip
    conn.execute("UPDATE reminder SET next_due = 0, fired_until = 0")  # as if a crash lost the bookkeeping
    assert again.fire_due() == 0
    assert len(sent(conn)) == 1


def test_a_cancel_or_move_withdraws_a_send_not_yet_left(setup):
    reminders, conn, clock, _ = setup
    first = make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    reminders.move("owner", first.id, date(2027, 1, 16), time(11))
    assert [state for _, _, state in sent(conn)] == ["FAILED"]
    second = make(reminders, "call", when=time(12))
    at(clock, 2027, 1, 15, 12, 1)
    reminders.fire_due()
    reminders.cancel("owner", second.id)
    assert [state for _, _, state in sent(conn)] == ["FAILED", "FAILED"]
    at(clock, 2027, 1, 16, 11, 1)
    reminders.fire_due()
    assert len(sent(conn)) == 3  # the moved one, at its new time


def test_a_flexible_reminder_due_in_quiet_hours_waits_until_they_end(setup):
    reminders, _, clock, _ = setup
    make(reminders, exact=False, when=time(22, 59))
    at(clock, 2027, 1, 15, 23, 30)  # late: the Mac was asleep, and now it is quiet hours
    assert reminders.fire_due() == 0
    at(clock, 2027, 1, 16, 8, 0, 1)
    assert reminders.fire_due() == 1


def test_an_exact_time_in_quiet_hours_is_refused_unless_allowed_at_night(setup):
    reminders, _, _, _ = setup
    with pytest.raises(ReminderRefused, match="quiet hours"):
        make(reminders, when=time(23, 30))
    assert make(reminders, when=time(23, 30), night_ok=True).first.hour == 23


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"start": date(2027, 1, 15), "when": time(8, 30)}, "passed"),
        ({"recipients": ("nobody",)}, "no such member"),
    ],
)
def test_a_reminder_that_cannot_be_kept_is_refused(setup, kwargs, reason):
    reminders, _, _, _ = setup
    with pytest.raises(ReminderRefused, match=reason):
        make(reminders, **kwargs)


def test_reminders_for_others_may_be_switched_off(setup, core_db):
    reminders, conn, clock, cfg = setup
    closed = Reminders(conn, reminders.outbox, cfg.locale, reminders.members, ZONE, (time(23), time(8)), False,
                       EventLog(conn), clock=clock)  # fmt: skip
    with pytest.raises(ReminderRefused, match="other"):
        make(closed, recipients=("member",))


def test_an_unknown_send_gets_one_more_marked_as_a_possible_duplicate(setup):
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    conn.execute(
        "UPDATE outbound SET state = 'UNKNOWN', last_error = 'Ambiguous' WHERE idempotency_key LIKE 'reminder:%'"
    )  # Telegram's answer never came, in normal work
    assert reminders.retry_unknown() == 1
    assert reminders.retry_unknown() == 0
    texts = [text for _, text, _ in sent(conn)]
    assert len(texts) == 2
    assert texts[1] != texts[0]
    assert texts[1].startswith(texts[0])


def test_list_cancel_and_move_are_the_creators_or_the_recipients(setup):
    reminders, _, _, _ = setup
    make(reminders, recipients=("member",))
    other = make(reminders, "secret", creator="member", recipients=("member",))
    with pytest.raises(ReminderRefused, match="no such reminder"):
        reminders.cancel("owner", other.id)


def test_an_unknown_send_of_a_cancelled_reminder_is_never_sent_again(setup):
    """The final review's I1."""
    reminders, conn, clock, _ = setup
    created = make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    conn.execute("UPDATE outbound SET state = 'SENDING' WHERE idempotency_key LIKE 'reminder:%'")
    reminders.cancel("owner", created.id)
    conn.execute("UPDATE outbound SET state = 'UNKNOWN', last_error = 'Ambiguous' WHERE state = 'SENDING'")
    assert reminders.retry_unknown() == 0


def test_an_unknown_send_a_crash_left_is_never_sent_again(setup):
    """The final review's I2, the owner's rule: after a crash nothing is resent by itself (spec 6.3)."""
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    conn.execute("UPDATE outbound SET state = 'UNKNOWN', last_error = NULL WHERE idempotency_key LIKE 'reminder:%'")
    assert reminders.retry_unknown() == 0


def test_an_old_unknown_send_is_not_sent_again(setup):
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 1)
    reminders.fire_due()
    conn.execute("UPDATE outbound SET state = 'UNKNOWN', last_error = 'Ambiguous'")
    at(clock, 2027, 1, 19, 10, 1)
    assert reminders.retry_unknown() == 0


@pytest.mark.parametrize(
    ("rule", "moved_to", "next_date"),
    [
        (Rule("weekly", weekdays=(0,)), date(2027, 1, 21), "2027-01-21"),  # a Monday reminder moved to a Thursday
        (Rule("monthly", day=15), date(2027, 1, 20), "2027-01-20"),
        (Rule("yearly", day=1, month=5), date(2027, 5, 3), "2027-05-03"),
    ],
)
def test_a_moved_anchored_reminder_comes_on_the_new_date(setup, rule, moved_to, next_date):
    """The final review's I3: the new date becomes the rule's anchor."""
    reminders, _, _, _ = setup
    created = make(reminders, rule=rule, start=date(2027, 1, 18) if rule.kind == "weekly" else date(2027, 1, 15))
    first, _ = reminders.move("owner", created.id, moved_to, time(11), exact=True)
    assert first.date().isoformat() == next_date


def test_a_weekly_reminder_on_several_days_is_not_moved_to_one(setup):
    reminders, _, _, _ = setup
    created = make(reminders, rule=Rule("weekly", weekdays=(0, 2, 4)), start=date(2027, 1, 18))
    with pytest.raises(ReminderRefused, match="several"):
        reminders.move("owner", created.id, date(2027, 1, 21), time(11), exact=True)


def test_a_move_takes_its_own_exactness_and_quiet_hours(setup):
    """The final review's I4."""
    reminders, conn, _, _ = setup
    flexible = make(reminders, exact=False)
    with pytest.raises(ReminderRefused, match="quiet hours"):
        reminders.move("owner", flexible.id, date(2027, 1, 16), time(23, 30), exact=True)
    reminders.move("owner", flexible.id, date(2027, 1, 16), time(19), exact=True)
    assert conn.execute("SELECT exact FROM reminder").fetchone()[0] == 1


def test_a_missed_count_never_counts_the_one_already_sent(setup):
    """The final review's M1."""
    reminders, conn, clock, _ = setup
    make(reminders, "take the pill", rule=Rule("daily"), when=time(10))
    at(clock, 2027, 1, 15, 10)
    reminders.fire_due()
    at(clock, 2027, 1, 17, 10, 30)
    reminders.fire_due()
    texts = [text for _, text, _ in sent(conn)]
    assert "(1 more were missed" in texts[1]


def test_a_day_the_old_rule_skipped_is_not_called_missed(setup):
    """#616: before #591 a reminder on the 31st skipped February, so its stored next time is March's; the first firing
    after the upgrade must not say that one more was missed."""
    reminders, conn, clock, _ = setup
    made = make(reminders, "pay the rent", rule=Rule.parse({"kind": "monthly", "day": 31}), start=date(2027, 1, 31),
                when=time(10), until_done=False)  # fmt: skip
    at(clock, 2027, 1, 31, 10)
    reminders.fire_due()
    stored = datetime(2027, 3, 31, 10, tzinfo=reminders.zone).timestamp()
    conn.execute("UPDATE reminder SET next_due = ? WHERE id = ?", (stored, made.id))
    at(clock, 2027, 3, 31, 10)
    reminders.fire_due()
    texts = [text for _, text, _ in sent(conn)]
    assert len(texts) == 2
    assert "missed" not in texts[1]


@pytest.mark.parametrize("kind", ["daily", "monthly", "yearly"])
def test_every_is_refused_where_it_means_nothing(kind):
    """The final review's M2."""
    spec = {"kind": kind, "every": 2, "day": 15, "month": 5}
    with pytest.raises(ValueError, match="every"):
        Rule.parse(spec)


def test_skip_through_advances_without_sending(setup):
    """Stage 4c part 4B: after a restore, what fell due between the snapshot and now is passed over, never sent: it
    may have gone out before the restore."""
    from klepa_core.reminders import skip_through

    reminders, conn, clock, _ = setup
    make(reminders, rule=Rule("daily"), until_done=False)
    make(reminders, "later today", when=time(18), until_done=False)
    at(clock, 2027, 1, 15, 13, 0)
    assert skip_through(conn, ZONE, clock.now, EventLog(conn)) == 1  # only the one due by now
    assert reminders.fire_due() == 0
    assert sent(conn) == []
    next_due = conn.execute("SELECT next_due FROM reminder WHERE text = 'pay the bill'").fetchone()[0]
    assert next_due == datetime(2027, 1, 16, 10, tzinfo=ZONE).timestamp()
    at(clock, 2027, 1, 15, 18, 0, 1)
    assert reminders.fire_due() == 1  # one not due at the restore comes as usual
