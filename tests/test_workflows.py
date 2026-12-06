"""Stage 5: workflows the family teaches by example (design 2026-12-06-klepa-stage5-workflows-design.md)."""

import pytest

from klepa_core import db
from klepa_core.events import EventLog
from klepa_core.workflows import WorkflowError, Workflows, approver, check_steps, fill_ins

MEMBERS = {"owner": "Owner", "member": "Member"}


@pytest.fixture
def conn(make_config):
    cfg = make_config()
    connection = db.connect(cfg.core_db_path)
    db.migrate(connection)
    db.seed(connection, cfg)
    return connection


@pytest.fixture
def store(conn):
    now = [1_800_000_000.0]
    flows = Workflows(conn, EventLog(conn), owner="owner", members=MEMBERS, clock=lambda: now[0])
    flows.now = now  # type: ignore[attr-defined]
    return flows


GOOD = [
    {"kind": "label", "text": "Bills {date}"},
    {"kind": "send", "to": "member"},
    {"kind": "remind", "to": "owner", "before_days": 2},
    {"kind": "summary", "on": "01-15"},
]


def test_steps_of_a_document_workflow_are_checked():
    assert [step["kind"] for step in check_steps("document", GOOD, space="shared", members=MEMBERS)] == [
        "label",
        "send",
        "remind",
        "summary",
    ]
    bad = [
        [{"kind": "pack", "queries": ["passport"]}],
        [{"kind": "send", "to": "member"}] * 7,
        [{"kind": "send", "to": "stranger"}],
        [{"kind": "remind", "to": "owner", "before_days": 61}],
        [{"kind": "summary", "on": "01-15"}, {"kind": "summary", "on": "02-15"}],
        [{"kind": "summary", "on": "13-40"}],
        [{"kind": "label", "text": "x" * 101}],
        [],
    ]
    for steps in bad:
        with pytest.raises(WorkflowError):
            check_steps("document", steps, space="shared", members=MEMBERS)
    assert check_steps("request", [{"kind": "pack", "queries": ["passport", "insurance"]}], space="shared",
                       members=MEMBERS)  # fmt: skip
    with pytest.raises(WorkflowError):
        check_steps("request", [{"kind": "label", "text": "x"}], space="shared", members=MEMBERS)
    with pytest.raises(WorkflowError):
        check_steps("request", [{"kind": "pack", "queries": []}], space="shared", members=MEMBERS)
    with pytest.raises(WorkflowError):
        check_steps("date", GOOD, space="shared", members=MEMBERS)


def test_a_personal_workflow_sends_only_to_its_own_person():
    steps = [{"kind": "send", "to": "member"}]
    assert check_steps("document", steps, space="personal:member", members=MEMBERS)
    with pytest.raises(WorkflowError):
        check_steps("document", steps, space="personal:owner", members=MEMBERS)
    with pytest.raises(WorkflowError):
        check_steps("document", [{"kind": "remind", "to": "member", "before_days": 1}], space="personal:owner",
                    members=MEMBERS)  # fmt: skip


def test_label_fill_ins_are_the_unknown_placeholders():
    assert fill_ins([{"kind": "label", "text": "Note {child} {date} {year} {sender}"}]) == ["child"]
    assert fill_ins([{"kind": "send", "to": "member"}]) == []


def test_the_owner_approves_shared_and_the_person_their_own(store):
    assert approver("shared", "owner") == "owner"
    assert approver("personal:member", "owner") == "member"
    shared, version = store.propose("member", "shared", "bills", "document", "a utility bill", GOOD)
    assert store.decide(shared, version, "member", True) is False
    assert store.active(shared) is None
    assert store.decide(shared, version, "owner", True) is True
    assert store.active(shared)[0] == 1
    assert store.decide(shared, version, "owner", True) is False  # decided already
    own, version = store.propose("member", "personal:member", "mine", "document", None, [GOOD[0]])
    assert store.decide(own, version, "owner", True) is False
    assert store.decide(own, version, "member", False) is True
    assert store.active(own) is None


def test_a_new_version_supersedes_and_rollback_brings_the_previous_back(store, conn):
    wid, v1 = store.propose("owner", "shared", "bills", "document", None, [GOOD[0]])
    store.decide(wid, v1, "owner", True)
    same, v2 = store.propose("owner", "shared", "bills", "document", None, GOOD[:2])
    assert (same, v2) == (wid, 2)
    store.decide(wid, v2, "owner", True)
    assert store.active(wid)[0] == 2
    assert store.rollback(wid, "member") is None
    assert store.rollback(wid, "owner") == 1
    assert store.active(wid)[0] == 1
    states = dict(conn.execute("SELECT version, state FROM workflow_version WHERE workflow_id = ?", (wid,)))
    assert states == {1: "active", 2: "rolled_back"}
    assert store.rollback(wid, "owner") is None  # nothing older to go back to


def test_stale_proposals_are_dropped(store, conn):
    wid, version = store.propose("owner", "shared", "bills", "document", None, [GOOD[0]])
    store.now[0] += 7 * 86400 + 1
    assert store.drop_stale() == 1
    assert store.decide(wid, version, "owner", True) is False
    assert conn.execute("SELECT state FROM workflow_version").fetchone()[0] == "dropped"


def test_visible_workflows_are_the_shared_and_the_persons_own(store):
    shared, v = store.propose("owner", "shared", "bills", "document", None, [GOOD[0]])
    store.decide(shared, v, "owner", True)
    mine, v = store.propose("member", "personal:member", "mine", "document", None, [GOOD[0]])
    store.decide(mine, v, "member", True)
    assert {row["name"] for row in store.visible("member")} == {"bills", "mine"}
    assert {row["name"] for row in store.visible("owner")} == {"bills"}
