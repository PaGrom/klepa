"""Stage 6: an old job becomes a reminder by fixed rules, or is skipped, or waits for a hand (move/mapping.py)."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from fakeold import at_job, command_job, cron_job, every_job, heartbeat_job
from klepa_core.move.mapping import propose
from klepa_core.move.old import OldJob, _fingerprint
from klepa_core.recurrence import Rule

ZONE = "Europe/Belgrade"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
PEOPLE = {11: "owner", 22: "member2"}
DAY_MS = 86_400_000


def job(row) -> OldJob:
    return OldJob(row["job"]["id"], row["job"]["name"], row["job"]["enabled"], row["payload_kind"], row["job"],
                  row["state"], _fingerprint(row["job"]["enabled"], row["job"]))  # fmt: skip


def ms(*args) -> int:
    return int(datetime(*args, tzinfo=ZoneInfo(ZONE)).timestamp() * 1000)


def test_yearly():
    p = propose(job(cron_job("a", "0 9 21 3 *", to=11, message="Birthday")), PEOPLE, ZONE, NOW)
    assert p.action == "reminder"
    assert p.reminder["rule"] == {"kind": "yearly", "day": 21, "month": 3}
    assert (p.reminder["at"], p.reminder["recipients"], p.reminder["text"]) == ("09:00", ["owner"], "Birthday")
    assert p.reminder["until_done"] is False


def test_daily():
    p = propose(job(cron_job("a", "30 10 * * *", to=22)), PEOPLE, ZONE, NOW)
    assert (p.reminder["rule"], p.reminder["at"], p.reminder["recipients"]) == ({"kind": "daily"}, "10:30", ["member2"])


def test_every_n_days_by_cron_starts_at_the_old_next_run():
    p = propose(job(cron_job("a", "30 10 */3 * *", to=11, next_ms=ms(2026, 12, 19, 10, 30))), PEOPLE, ZONE, NOW)
    assert p.reminder["rule"] == {"kind": "days", "every": 3}
    assert (p.reminder["start"], p.reminder["at"]) == ("2026-12-19", "10:30")
    assert p.reminder["old_next"] == "2026-12-19T10:30:00+01:00"


def test_every_whole_days():
    row = every_job("a", 60 * DAY_MS, to=11, anchor_ms=ms(2026, 10, 1, 8, 0), next_ms=ms(2027, 1, 30, 8, 0))
    p = propose(job(row), PEOPLE, ZONE, NOW)
    assert p.reminder["rule"] == {"kind": "days", "every": 60}
    assert (p.reminder["start"], p.reminder["at"]) == ("2027-01-30", "08:00")


def test_every_that_is_not_whole_days_is_unmapped():
    row = every_job("a", DAY_MS + 3_600_000, to=11, anchor_ms=0, next_ms=ms(2027, 1, 1, 8, 0))
    assert propose(job(row), PEOPLE, ZONE, NOW).action == "unmapped"


def test_at_in_the_future_is_once():
    p = propose(job(at_job("a", "2027-02-01T08:15:00Z", to=11)), PEOPLE, ZONE, NOW)
    assert p.reminder["rule"] == {"kind": "once"}
    assert (p.reminder["start"], p.reminder["at"]) == ("2027-02-01", "09:15")  # in the job's zone


@pytest.mark.parametrize(
    ("row", "action", "reason"),
    [
        (at_job("a", "2026-11-21T08:00:00Z", to=11), "skip", "past"),
        (cron_job("a", "0 9 * * *", to=11, enabled=False), "skip", "disabled"),
        (at_job("a", "2027-02-01T08:15:00Z", to=11, enabled=False), "skip", "disabled"),
        (heartbeat_job("a"), "skip", "service"),
        (command_job("a", "0 8 * * *"), "unmapped", "command job"),
        (cron_job("a", "0 9 * * *", to=None), "unmapped", "no recipient"),
        (cron_job("a", "0 9 * * *", to=99), "unmapped", "unknown recipient"),
        (cron_job("a", "0 9 * * 1-5", to=11), "unmapped", "schedule not readable"),
        (cron_job("a", "*/15 * * * *", to=11), "unmapped", "schedule not readable"),
        (cron_job("a", "0 9 * * *", to=11, message="  "), "unmapped", "no text"),
    ],
)
def test_skips_and_unmapped(row, action, reason):
    p = propose(job(row), PEOPLE, ZONE, NOW)
    assert (p.action, p.reason, p.reminder) == (action, reason, None)


def test_the_person_may_be_named_only_in_the_delivery():
    p = propose(job(cron_job("a", "0 9 * * *", to=22, via="delivery")), PEOPLE, ZONE, NOW)
    assert p.reminder["recipients"] == ["member2"]


def test_the_delivery_wins_over_the_chat_the_job_was_made_in():
    """The rehearsal (#405): member2 asked the old Klepa to remind the owner; the job was made in member2's chat and is
    delivered to the owner's."""
    row = cron_job("a", "0 9 * * *", to=22)
    row["job"]["delivery"] |= {"channel": "telegram", "to": "telegram:11"}
    assert propose(job(row), PEOPLE, ZONE, NOW).reminder["recipients"] == ["owner"]


def test_a_job_in_another_zone_than_the_installs_waits_for_a_hand():
    """Reminders keep the install's zone: a job kept in another needs its times settled by hand."""
    other = propose(job(cron_job("a", "0 9 * * *", to=11, tz="Asia/Tokyo")), PEOPLE, ZONE, NOW)
    assert (other.action, other.reason) == ("unmapped", "another time zone")
    none = propose(job(cron_job("a", "0 9 * * *", to=11, tz=None)), PEOPLE, ZONE, NOW)
    assert (none.action, none.reminder["at"]) == ("reminder", "09:00")


def test_the_last_status_is_carried():
    p = propose(job(cron_job("a", "0 9 * * *", to=11, status="error")), PEOPLE, ZONE, NOW)
    assert p.reminder["old_status"] == "error"
    skipped = propose(job(cron_job("a", "0 9 * * *", to=11, enabled=False, status="error")), PEOPLE, ZONE, NOW)
    assert skipped.old_status == "error"


def test_every_reminder_proposal_parses_as_a_rule():
    rows = [
        cron_job("a", "0 9 21 3 *", to=11),
        cron_job("b", "30 10 * * *", to=11),
        cron_job("c", "30 10 */3 * *", to=11, next_ms=ms(2026, 12, 19, 10, 30)),
        every_job("d", 2 * DAY_MS, to=11, anchor_ms=ms(2026, 12, 1, 8, 0), next_ms=ms(2026, 12, 19, 8, 0)),
        at_job("e", "2027-02-01T08:15:00Z", to=11),
    ]
    for row in rows:
        p = propose(job(row), PEOPLE, ZONE, NOW)
        assert p.action == "reminder"
        Rule.parse(p.reminder["rule"])


def test_the_person_may_be_named_only_in_the_jobs_owner():
    """#397: some old jobs keep the chat only under owner.sessionKey."""
    row = cron_job("a", "0 9 * * *", to=22)
    row["job"]["owner"] = {"sessionKey": row["job"].pop("sessionKey")}
    assert propose(job(row), PEOPLE, ZONE, NOW).reminder["recipients"] == ["member2"]


def test_a_session_key_that_names_no_chat_does_not_hide_the_owners():
    """Review of #445, M9: each key is tried in turn."""
    row = cron_job("a", "0 9 * * *", to=22)
    row["job"]["owner"] = {"sessionKey": row["job"].pop("sessionKey")}
    row["job"]["sessionKey"] = "agent:main:main"
    assert propose(job(row), PEOPLE, ZONE, NOW).reminder["recipients"] == ["member2"]
