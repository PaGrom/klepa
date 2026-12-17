"""Stage 6: the private move file (move/movefile.py). Drafted by the rules, completed by hand, checked, and settled
against the old Klepa's jobs as they are at the cut-over."""

import json
from datetime import UTC, datetime

import pytest

from fakeold import change_job, command_job, cron_job, make_old
from helpers import MEMBER, OWNER
from klepa_core.move import movefile
from klepa_core.move.old import OldKlepa

ZONE = "Europe/Berlin"  # the test config's
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
NOTES = "Prefers short answers. Our car is blue."


def old_klepa(tmp_path, jobs=None):
    jobs = jobs if jobs is not None else [
        cron_job("birthday", "0 9 21 3 *", to=OWNER, tz=ZONE, message="SECRET-birthday-text"),
        cron_job("pills", "30 10 * * *", to=MEMBER, tz=ZONE, message="SECRET-pills-text"),
        command_job("dose", "0 8 * * *"),
    ]  # fmt: skip
    root = make_old(tmp_path / "old", jobs=jobs, allow=[OWNER, MEMBER], workspace_files={"USER.md": NOTES})
    return OldKlepa.open(root)


def completed(move):
    """What Claude adds by hand: the command job's meaning, a habit and a fact."""
    for entry in move["jobs"]:
        if entry["job_id"] == "dose":
            entry |= {
                "action": "reminder",
                "by": "claude",
                "reminder": {"recipients": ["owner", "member"], "text": "the monthly dose",
                             "rule": {"kind": "monthly", "day": 11}, "start": "2026-12-11", "at": "09:00",
                             "until_done": True, "old_next": None, "old_status": None},
            }  # fmt: skip
    move["habits"] = [{"person": "owner", "kind": "length", "value": "short answers",
                       "quote": "Prefers short answers.", "source": "USER.md"}]  # fmt: skip
    move["facts"] = [{"person": "owner", "space": "shared", "statement": "the car is blue",
                      "quote": "Our car is blue.", "source": "USER.md"}]  # fmt: skip
    return move


def test_draft_maps_every_job_and_holds_the_sources(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = movefile.draft(old, cfg, NOW)
    assert [(e["job_id"], e["action"], e["by"]) for e in move["jobs"]] == [
        ("birthday", "reminder", "rules"), ("pills", "reminder", "rules"), ("dose", "unmapped", "rules"),
    ]  # fmt: skip
    assert move["sources"] == {"USER.md": NOTES}
    assert move["old_agents"] == ["ai.openclaw.gateway"]
    assert (move["habits"], move["facts"], move["left_out"]) == ([], [], [])


def test_the_draft_is_private_and_never_overwritten(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    path = movefile.write_draft(cfg, old, NOW)
    assert path == cfg.data_dir / "move.json"
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(movefile.MoveFileError):
        movefile.write_draft(cfg, old, NOW)


def test_check_passes_a_completed_file(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    assert movefile.check(completed(movefile.draft(old, cfg, NOW)), old, cfg, NOW) == []


def no_text_in(problems):
    return not any("SECRET" in p or "car is blue" in p or "short answers" in p for p in problems)


def test_check_flags_a_job_left_unmapped(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    problems = movefile.check(movefile.draft(old, cfg, NOW), old, cfg, NOW)
    assert len(problems) == 1
    assert "check dose" in problems[0]


@pytest.mark.parametrize(
    "spoil",
    [
        lambda m: m["jobs"][0]["reminder"].update(recipients=["nobody"]),
        lambda m: m["jobs"][0]["reminder"].update(rule={"kind": "weekly"}),
        lambda m: m["jobs"][0]["reminder"].update(text=" "),
        lambda m: m["jobs"][0]["reminder"].update(at="25:00"),
        lambda m: m["habits"][0].update(value="x " * 61, quote="x " * 61),
        lambda m: m["habits"][0].update(quote="not in the notes"),
        lambda m: m["habits"][0].update(kind="mood"),
        lambda m: m["habits"][0].update(source="MISSING.md"),
        lambda m: m["habits"][0].update(person="nobody"),
        lambda m: m["facts"][0].update(space="personal:member"),
        lambda m: m["facts"][0].update(statement="the car is blue since 2019"),
    ],
)
def test_check_names_what_is_wrong_without_its_text(tmp_path, make_config, spoil):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    spoil(move)
    problems = movefile.check(move, old, cfg, NOW)
    assert len(problems) == 1
    assert no_text_in(problems)


def test_settle_keeps_the_files_entry_for_an_unchanged_job(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    move["jobs"][0]["reminder"]["text"] = "a gist by hand"
    entries = movefile.settle(move, old.jobs(), movefile.people(cfg), ZONE, NOW)
    assert entries[0]["reminder"]["text"] == "a gist by hand"
    assert not entries[0].get("changed")


def test_settle_remaps_a_changed_job(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    change_job(old.root, cron_job("pills", "45 11 * * *", to=MEMBER, tz=ZONE, message="SECRET-pills-text"))
    entries = movefile.settle(move, old.jobs(), movefile.people(cfg), ZONE, NOW)
    [pills] = [e for e in entries if e["job_id"] == "pills"]
    assert (pills["reminder"]["at"], pills["changed"], pills["by"]) == ("11:45", True, "rules")


def test_settle_adds_a_new_job_and_marks_a_gone_one(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    change_job(old.root, cron_job("new", "0 7 * * *", to=OWNER, tz=ZONE))
    move["jobs"].append(dict(move["jobs"][0], job_id="vanished", name="job vanished"))
    entries = {e["job_id"]: e for e in movefile.settle(move, old.jobs(), movefile.people(cfg), ZONE, NOW)}
    assert entries["new"]["action"] == "reminder"
    assert entries["vanished"]["action"] == "gone"


def test_settle_stops_on_a_job_the_rules_cannot_map(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    change_job(old.root, command_job("another", "0 6 * * *"))
    with pytest.raises(movefile.Unsettled) as raised:
        movefile.settle(move, old.jobs(), movefile.people(cfg), ZONE, NOW)
    assert raised.value.names == ["check another"]


def test_load_reads_back_what_was_written(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    movefile.write_draft(cfg, old, NOW)
    assert movefile.load(cfg)["version"] == 1
    (cfg.data_dir / "move.json").write_text(json.dumps({"version": 9}))
    with pytest.raises(movefile.MoveFileError):
        movefile.load(cfg)
