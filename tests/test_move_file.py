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


def ms(moment):
    return int(moment.timestamp() * 1000)


def test_settle_takes_the_old_next_time_fresh_for_an_unchanged_job(tmp_path, make_config):
    """Final review C1: the draft's next time is days old at the cut-over; the old Klepa's own is what counts."""
    cfg = make_config()
    old = old_klepa(tmp_path, jobs=[
        cron_job("every3", "30 10 */3 * *", to=OWNER, tz=ZONE, next_ms=ms(datetime(2026, 12, 18, 9, 30, tzinfo=UTC))),
    ])  # fmt: skip
    move = movefile.draft(old, cfg, NOW)
    move["jobs"][0]["reminder"]["text"] = "a gist by hand"
    later = datetime(2026, 12, 24, 9, 28, tzinfo=UTC)
    change_job(old.root, cron_job("every3", "30 10 */3 * *", to=OWNER, tz=ZONE, next_ms=ms(later)))
    [entry] = movefile.settle(move, old.jobs(), movefile.people(cfg), ZONE, later)
    assert not entry.get("changed")
    assert entry["reminder"]["text"] == "a gist by hand"
    assert datetime.fromisoformat(entry["reminder"]["old_next"]) == later
    assert entry["reminder"]["start"] == "2026-12-24"


def test_check_flags_a_naive_old_next(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    [dose] = [e for e in move["jobs"] if e["job_id"] == "dose"]
    dose["reminder"]["old_next"] = "2026-12-11T09:00:00"
    assert [p for p in movefile.check(move, old, cfg, NOW) if "old_next" in p]


def test_check_refuses_two_habits_of_one_kind_for_one_person(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    move["habits"].append(dict(move["habits"][0]))
    assert [p for p in movefile.check(move, old, cfg, NOW) if p.startswith("habit 1")]


def test_check_reads_the_quotes_against_the_notes_as_they_are_now(tmp_path, make_config):
    """Final review I5: the old Klepa rewrites its notes; a quote gone since the draft is found before the day."""
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    (old.workspace() / "USER.md").write_text("Prefers short answers.", encoding="utf-8")
    assert [p for p in movefile.check(move, old, cfg, NOW) if p.startswith("fact 0")]


def test_changed_names_the_jobs_the_rules_will_map_again(tmp_path, make_config):
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    change_job(old.root, cron_job("pills", "45 11 * * *", to=MEMBER, tz=ZONE, message="SECRET-pills-text"))
    change_job(old.root, cron_job("new", "0 7 * * *", to=OWNER, tz=ZONE))
    assert sorted(movefile.changed(move, old.jobs())) == ["job new", "job pills"]


@pytest.mark.parametrize(
    "spoil",
    [
        lambda m: m["facts"][0].update(field_kind=None, field_value=1234),
        lambda m: m["habits"].insert(0, "a habit by hand"),
        lambda m: m["facts"].insert(0, ["not", "an", "entry"]),
        lambda m: m["jobs"].append({"job_id": "gone-by-hand", "action": "skip", "reason": "x"}),
        lambda m: m["jobs"][0].pop("name"),
        lambda m: m["jobs"].insert(0, 5),  # review of #445, M7: settle drops it; check must name it
    ],
)
def test_check_lists_a_malformed_hand_edit_instead_of_failing(tmp_path, make_config, spoil):
    """#397: the owner edits move.json by hand; a wrong shape is a problem to name, not a crash."""
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    spoil(move)
    problems = movefile.check(move, old, cfg, NOW)
    assert problems
    assert no_text_in(problems)


def test_a_malformed_job_is_named_by_its_id(tmp_path, make_config):
    """Review of #445, M8: the index is into the settled list, not the file: the job's id finds it."""
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    ident = move["jobs"][0]["job_id"]
    move["jobs"][0].pop("name")
    assert any(repr(ident) in problem for problem in movefile.check(move, old, cfg, NOW))


def test_a_number_grouped_another_way_passes_and_a_lost_point_does_not():
    """#624: the move's own check reads numbers as Core's memory does."""
    from klepa_core.move.movefile import _fact_problem

    fact = {"person": "owner", "space": "shared", "source": "notes", "quote": "Total: 1.234,56 EUR",
            "field_kind": "number"}  # fmt: skip
    sources = {"notes": "**Total:** 1.234,56 EUR"}
    good, bad = "1234.56", "123456"
    assert _fact_problem(fact | {"statement": f"it is {good}", "field_value": good}, {"owner"}, sources) is None
    problem = _fact_problem(fact | {"statement": f"it is {bad}", "field_value": bad}, {"owner"}, sources)
    assert problem == "the field's value is not in the quote"


WRONG = (
    None, True, False, 0, 1, -1, 1.5, 10**12, 20261220, "", " ", "x", "7", "2026-12-20", "25:00",
    "2026-12-20T10:30:00+01:00", "line\nline", "y" * 5000, "\ud800", [], ["x"], [1], [None], [["owner"]],
    ["owner", "owner"], {}, {"a": 1}, {"kind": "once"}, {"kind": "weekly", "weekdays": ["x"]}, "owner", "member",
    "reminder", "skip", "gone", "shared", "USER.md", "Our car is blue.",
)  # fmt: skip


def test_a_broken_character_in_the_old_notes_does_not_stop_the_move(tmp_path, make_config):
    """`sources` is what the draft was made from, for the hand to read; the move reads the old Klepa itself."""
    cfg = make_config()
    old = old_klepa(tmp_path)
    move = completed(movefile.draft(old, cfg, NOW))
    move["sources"]["instructions:111111"] = "half a face \ud83d"
    movefile.path(cfg).write_text(json.dumps(move), encoding="utf-8")
    assert movefile.check(movefile.load(cfg), old, cfg, NOW) == []


def edits(value, path=()):
    """Every place of the file: replaced with each wrong value, taken out, or given one more of its kind."""
    for key in value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ():
        here = (*path, key)
        yield here, "gone", None
        yield from ((here, "wrong", wrong) for wrong in WRONG)
        yield here, "twice", None
        yield from edits(value[key], here)


def edited(move, path, how, wrong):
    move = json.loads(json.dumps(move))
    at = move
    for key in path[:-1]:
        at = at[key]
    if how == "gone":
        del at[path[-1]]
    elif how == "wrong":
        at[path[-1]] = wrong
    elif isinstance(at, list):
        at.append(json.loads(json.dumps(at[path[-1]])))
    else:
        at["extra"] = at[path[-1]]
    return move


def test_every_file_check_passes_can_be_applied(tmp_path, make_config):
    """#449: apply runs once the old Klepa is stopped, so a file that passes the check and then fails in apply leaves
    the family without any Klepa until it is mended by hand."""
    import sqlite3
    from contextlib import closing

    from klepa_core import db
    from klepa_core.move import apply as moving
    from klepa_core.move import cutover

    cfg = make_config()
    old = old_klepa(tmp_path)
    good = completed(movefile.draft(old, cfg, NOW))
    good["facts"].append(good["facts"][0] | {"entity": "car", "field_kind": "text", "field_value": "blue"})  # each key
    good["facts"].append(good["facts"][0] | {"field_value": "blue"})  # its kind forgotten
    assert movefile.check(good, old, cfg, NOW) == []
    with closing(db.connect(tmp_path / "seed.db")) as seed:
        db.migrate(seed)
        failed, passed = [], 0
        for path, how, wrong in edits({key: value for key, value in good.items() if key != "sources"}):
            if path[:2] in (("jobs", 1), ("facts", 0)):  # another entry has every key of these: nothing new
                continue
            move = edited(good, path, how, wrong)
            movefile.path(cfg).write_text(json.dumps(move), encoding="utf-8")
            try:
                move = movefile.load(cfg)
            except movefile.MoveFileError:  # the preflight stops there too
                continue
            if movefile.check(move, old, cfg, NOW):
                continue
            passed += 1
            with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
                seed.backup(conn)
                conn.row_factory = seed.row_factory
                try:
                    entries = movefile.settle(move, old.jobs(), movefile.people(cfg), cfg.timezone, NOW)
                    applied = moving.apply(cfg, conn, entries, move, old.sources(), now=NOW, silent_from=NOW)
                    json.dumps([cutover._plain(item) for item in move["left_out"]] + applied.skipped)
                    [cutover._rule(rule) for _, _, rule, _ in applied.reminders]
                except Exception as exc:
                    failed.append(f"{path} {how} {str(wrong)[:40]!r}: {type(exc).__name__}: {exc}"[:200])
    assert not failed, "\n".join(failed)
    assert passed > 50
