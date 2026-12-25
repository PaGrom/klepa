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


def test_a_null_in_a_step_is_as_if_left_out():
    """#208."""
    steps = [{"kind": "remind", "to": "owner", "before_days": None}]
    assert check_steps("document", steps, space="shared", members=MEMBERS)[0]["before_days"] == 0
    with pytest.raises(WorkflowError, match="MM-DD"):
        check_steps("document", [{"kind": "summary", "on": None}], space="shared", members=MEMBERS)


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


# ---- Task 2: running a workflow ------------------------------------------------------------------------------------
import json  # noqa: E402
from datetime import time  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from helpers import MEMBER, OWNER, Clock  # noqa: E402
from klepa_core.gatekeeper.outbox import Outbox  # noqa: E402
from klepa_core.knowledge import Knowledge, RecordSource  # noqa: E402
from klepa_core.reminders import Reminders  # noqa: E402
from klepa_core.search import index_names  # noqa: E402
from klepa_core.workflows import Runner  # noqa: E402

ZONE = ZoneInfo("Europe/Berlin")


@pytest.fixture
def scene(core_db):
    cfg, conn, _ = core_db
    clock = Clock()  # 2027-01-15 09:00 in the family's zone
    events = EventLog(conn)
    outbox = Outbox(conn, None, events, clock=clock)
    members = {member.person_id: member for member in cfg.members}
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, events, clock=clock)
    knowledge = Knowledge(conn, events, clock=clock, zone=ZONE)
    flows = Workflows(conn, events, owner="owner", members={m: v.name for m, v in members.items()}, clock=clock)
    runner = Runner(conn, flows, outbox, reminders, knowledge, cfg.incoming_dir, members, cfg.locale, tz=ZONE,
                    clock=clock)  # fmt: skip
    return conn, flows, runner, clock, knowledge


def add(conn, ident, space="shared", *, sender="owner", name="bill.pdf", label=None):
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, "
        "state, label, file_id) VALUES (?, ?, 'file', ?, ?, ?, 'application/pdf', 3, ?, '2027-01-15T08:00:00Z', "
        "1800000000, 'telegram', ?, 7, 7, ?, ?, 'stored', ?, 'FILE1')",
        (ident, space, name, name, f"2027/01/{ident}", "a" * 64, OWNER if sender == "owner" else MEMBER, sender,
         f"k:{ident}", label),
    )  # fmt: skip
    index_names(conn, ident, name, None)


def approved(flows, steps, *, space="shared", trigger="document", name="bills", by="owner"):
    wid, version = flows.propose(by, space, name, trigger, None, steps)
    assert flows.decide(wid, version, "owner" if space == "shared" else space.removeprefix("personal:"), True)
    return wid


def outbound(conn):
    return [
        (row["chat_id"], row["method"], json.loads(row["payload"]))
        for row in conn.execute("SELECT chat_id, method, payload FROM outbound ORDER BY id")
    ]


def test_a_run_labels_tags_and_forwards_the_record(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    wid = approved(flows, [{"kind": "label", "text": "Bills {date}"}, {"kind": "send", "to": "member"}])
    results = runner.run(wid, "owner", OWNER, "r1")
    assert [(r.kind, r.ok) for r in results] == [("label", True), ("send", True)]
    row = conn.execute("SELECT label, label_by, tags FROM evidence WHERE id = 'r1'").fetchone()
    assert (row["label"], row["label_by"]) == ("Bills 2027-01-15", "workflow")
    assert f"wf:{wid}" in json.loads(row["tags"])
    to_member = [item for item in outbound(conn) if item[0] == MEMBER]
    assert [method for _, method, _ in to_member] == ["sendMessage", "sendDocument"]
    assert "Owner" in to_member[0][2]["text"]
    assert conn.execute("SELECT COUNT(*) FROM disclosure_log WHERE person_id = 'member' AND item = 'r1'").fetchone()[0]
    assert any(chat == OWNER and method == "sendMessage" for chat, method, _ in outbound(conn))  # the run's line


def test_a_name_the_person_gave_is_never_overwritten(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "r1", label="Rent for May")
    wid = approved(flows, [{"kind": "label", "text": "Bills"}])
    (result,) = runner.run(wid, "owner", OWNER, "r1")
    assert result.ok is False
    assert conn.execute("SELECT label FROM evidence WHERE id = 'r1'").fetchone()[0] == "Rent for May"
    conn.execute("UPDATE evidence SET label = 'Bills', label_by = 'workflow' WHERE id = 'r1'")
    wid2 = approved(flows, [{"kind": "label", "text": "Utility {year}"}], name="utility")
    (result,) = runner.run(wid2, "owner", OWNER, "r1")
    assert result.ok
    assert conn.execute("SELECT label FROM evidence WHERE id = 'r1'").fetchone()[0] == "Utility 2027"


def test_a_record_the_presser_may_not_see_is_refused_and_nothing_is_done(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "secret", space="personal:member", sender="member")
    wid = approved(flows, [{"kind": "label", "text": "Bills"}])
    results = runner.run(wid, "owner", OWNER, "secret")
    assert all(not r.ok for r in results)
    assert conn.execute("SELECT label, tags FROM evidence WHERE id = 'secret'").fetchone()[:] == (None, "[]")
    assert conn.execute("SELECT COUNT(*) FROM workflow_run").fetchone()[0] == 0


def test_a_send_to_a_member_who_may_not_see_the_record_is_refused_and_the_rest_runs(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "mine", space="personal:owner")
    wid = approved(flows, [{"kind": "send", "to": "member"}, {"kind": "label", "text": "Bills"}])
    results = runner.run(wid, "owner", OWNER, "mine")
    assert [(r.kind, r.ok) for r in results] == [("send", False), ("label", True)]
    assert not [item for item in outbound(conn) if item[0] == MEMBER]


def test_the_same_record_is_not_run_twice(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    wid = approved(flows, [{"kind": "send", "to": "member"}])
    assert runner.run(wid, "owner", OWNER, "r1")
    assert runner.run(wid, "owner", OWNER, "r1") == []
    assert len([item for item in outbound(conn) if item[0] == MEMBER and item[1] == "sendDocument"]) == 1


def test_a_remind_step_waits_for_a_date_and_sets_it_once_found(scene):
    conn, flows, runner, _, knowledge = scene
    add(conn, "r1")
    conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES ('r1', 'h', 'shared', 'queued', 0)"
    )
    wid = approved(flows, [{"kind": "remind", "to": "owner", "before_days": 2}])
    (result,) = runner.run(wid, "owner", OWNER, "r1")
    assert (result.ok, result.detail) == (True, "waiting")
    assert runner.due() == 0
    knowledge.remember(person="owner", space="shared", statement="The bill is due on 2027-02-10",
                       source=RecordSource("r1", 1, "due 2027-02-10"), quote="due 2027-02-10",
                       field_kind="date", field_value="2027-02-10", external=False)  # fmt: skip
    assert runner.due() == 1
    reminder = conn.execute(
        "SELECT r.start_date, r.at_time, r.recipients, i.fact_key FROM reminder r JOIN item i ON i.id = r.item_id"
    ).fetchone()
    assert (reminder["start_date"], reminder["at_time"]) == ("2027-02-08", "09:00")
    assert json.loads(reminder["recipients"]) == ["owner"]
    assert reminder["fact_key"]
    assert runner.due() == 0


def test_a_remind_step_takes_no_day_someone_kept_private(scene):
    """#739: its text would tell the other member the day."""
    conn, flows, runner, _, knowledge = scene
    add(conn, "r1")
    for space, day in (("personal:owner", "2027-02-10"), ("shared", "2027-03-10")):
        knowledge.remember(person="owner", space=space, statement=f"It is due on {day}",
                           source=RecordSource("r1", 1, f"due {day}"), quote=f"due {day}",
                           field_kind="date", field_value=day, external=False)  # fmt: skip
    wid = approved(flows, [{"kind": "remind", "to": "member", "before_days": 2}])
    (result,) = runner.run(wid, "owner", OWNER, "r1")
    assert result.ok
    assert [row[0] for row in conn.execute("SELECT start_date FROM reminder")] == ["2027-03-08"]


def test_a_remind_step_with_no_date_after_extraction_says_so(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES ('r1', 'h', 'shared', 'done', 0)"
    )
    wid = approved(flows, [{"kind": "remind", "to": "owner", "before_days": 0}])
    (result,) = runner.run(wid, "owner", OWNER, "r1")
    assert (result.ok, result.detail) == (False, "no_date")


def test_a_pack_sends_what_it_finds_and_names_what_it_did_not(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "pass", name="passport.pdf")
    add(conn, "ins", name="insurance.pdf")
    wid = approved(flows, [{"kind": "pack", "queries": ["passport", "insurance", "tickets"]}], trigger="request",
                   name="trip")  # fmt: skip
    results = runner.run(wid, "member", MEMBER)
    assert [(r.ok, r.detail) for r in results] == [(True, "passport.pdf"), (True, "insurance.pdf"),
                                                   (False, "tickets")]  # fmt: skip
    docs = [item for item in outbound(conn) if item[1] == "sendDocument"]
    assert [chat for chat, _, _ in docs] == [MEMBER, MEMBER]
    line = [payload["text"] for chat, method, payload in outbound(conn) if method == "sendMessage"][-1]
    assert "tickets" in line


def test_a_merged_record_runs_on_the_document_it_went_into(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "kept")
    conn.execute("INSERT INTO merged_record(old_id, into_id, sha256) VALUES ('gone', 'kept', ?)", ("a" * 64,))
    wid = approved(flows, [{"kind": "label", "text": "Bills"}])
    assert runner.run(wid, "owner", OWNER, "gone")[0].ok
    assert conn.execute("SELECT label FROM evidence WHERE id = 'kept'").fetchone()[0] == "Bills"


def test_a_run_uses_the_version_active_at_the_press(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    wid = approved(flows, [{"kind": "label", "text": "First"}])
    flows.propose("owner", "shared", "bills", "document", None, [{"kind": "label", "text": "Second"}])  # not approved
    runner.run(wid, "owner", OWNER, "r1")
    assert conn.execute("SELECT label FROM evidence WHERE id = 'r1'").fetchone()[0] == "First"
    assert conn.execute("SELECT version FROM workflow_run").fetchone()[0] == 1


# ---- the yearly summary (Task 4) -----------------------------------------------------------------------------------
def tagged(conn, ident, wid, at, label):
    conn.execute(
        "UPDATE evidence SET tags = ?, received_at = ?, message_date = NULL, label = ? WHERE id = ?",
        (json.dumps([f"wf:{wid}"]), at, label, ident),
    )


def test_a_january_summary_lists_last_years_tagged_records_once(scene):
    conn, flows, runner, _, _ = scene
    wid = approved(flows, [{"kind": "label", "text": "Receipt {date}"}, {"kind": "summary", "on": "01-15"}])
    for ident, at in (("a", "2026-03-01T10:00:00Z"), ("b", "2026-11-20T10:00:00Z"), ("c", "2027-01-10T10:00:00Z")):
        add(conn, ident)
        tagged(conn, ident, wid, at, f"Receipt {ident}")
    add(conn, "d")  # not collected by the workflow
    tagged(conn, "d", wid + 1, "2026-05-05T10:00:00Z", "Other d")
    assert runner.summaries("2027-01-15") == 1
    sent = [(chat, payload["text"]) for chat, _, payload in outbound(conn)]
    assert len(sent) == 1
    chat, text = sent[0]
    assert chat == OWNER
    assert "Receipt a" in text
    assert "Receipt b" in text
    assert "Receipt c" not in text
    assert "Other d" not in text
    assert runner.summaries("2027-01-15") == 0  # once a year
    assert runner.summaries("2027-01-16") == 0  # not its day


def test_an_empty_summary_says_so(scene):
    conn, flows, runner, _, _ = scene
    approved(flows, [{"kind": "label", "text": "Receipt"}, {"kind": "summary", "on": "06-01"}])
    assert runner.summaries("2027-06-01") == 1
    text = outbound(conn)[0][2]["text"]
    assert text == runner.locale.text("workflow_summary_empty").format(name="bills", year=2027)


def test_the_workflows_job_runs_at_0905(core_db):
    from klepa_core.restore import _settle_daily_jobs
    from klepa_core.workflows import SUMMARY_AT

    assert time(9, 5) == SUMMARY_AT
    cfg, conn, _ = core_db
    _settle_daily_jobs(conn, cfg, ZONE, 1_800_000_000.0)  # 09:00 in the family's zone: still to run today
    assert conn.execute("SELECT 1 FROM job_run WHERE name = 'workflows'").fetchone() is None
    _settle_daily_jobs(conn, cfg, ZONE, 1_800_000_000.0 + 600)  # 09:10: counts as run
    assert conn.execute("SELECT last_day FROM job_run WHERE name = 'workflows'").fetchone()[0] == "2027-01-15"


# ---- the final review's fixes --------------------------------------------------------------------------------------
def dated(knowledge, record, space="shared", person="owner"):
    knowledge.remember(person=person, space=space, statement="The bill is due on 2027-02-10",
                       source=RecordSource(record, 1, "due 2027-02-10"), quote="due 2027-02-10",
                       field_kind="date", field_value="2027-02-10", external=False)  # fmt: skip


def test_a_remind_for_a_member_who_may_not_see_the_record_is_refused_and_the_rest_runs(scene):
    """The final review's I1: a personal record's name and date never reach another member through a reminder."""
    conn, flows, runner, _, knowledge = scene
    add(conn, "mine", space="personal:owner")
    dated(knowledge, "mine", space="personal:owner")
    wid = approved(flows, [{"kind": "remind", "to": "member", "before_days": 3}, {"kind": "label", "text": "Bills"}])
    results = runner.run(wid, "owner", OWNER, "mine")
    assert [(r.kind, r.ok) for r in results] == [("remind", False), ("label", True)]
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0


@pytest.mark.parametrize("table", ["job", "reading"])
def test_a_remind_step_waits_while_the_record_is_still_read(scene, table):
    """The final review's I2: a photo pressed at once has no extraction yet; the step waits for its date."""
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    if table == "job":
        conn.execute(
            "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES ('r1', 'pdf', 'queued', 1, 1)"
        )
    else:
        conn.execute(
            "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) "
            "VALUES ('r1', 1, 'shared', 'running', 1)"
        )
    wid = approved(flows, [{"kind": "remind", "to": "owner", "before_days": 2}])
    (result,) = runner.run(wid, "owner", OWNER, "r1")
    assert (result.ok, result.detail) == (True, "waiting")


def test_a_record_with_text_not_yet_extracted_waits(scene):
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('r1', 1, 'due', 'pdf', 1)"
    )
    wid = approved(flows, [{"kind": "remind", "to": "owner", "before_days": 2}])
    (result,) = runner.run(wid, "owner", OWNER, "r1")
    assert result.detail == "waiting"


def test_a_member_gone_from_the_config_refuses_only_that_step(scene, core_db):
    """The final review's I4: the spec's edge call, that step refused and the rest run."""
    conn, flows, runner, _, _ = scene
    add(conn, "r1")
    wid = approved(flows, [{"kind": "send", "to": "member"}, {"kind": "label", "text": "Bills"}])
    gone = {person: member for person, member in runner.members.items() if person != "member"}
    later = Runner(conn, flows, runner.outbox, runner.reminders, runner.knowledge, runner.incoming_dir, gone,
                   runner.locale, tz=ZONE, clock=runner.clock)  # fmt: skip
    results = later.run(wid, "owner", OWNER, "r1")
    assert [(r.kind, r.ok) for r in results] == [("send", False), ("label", True)]


def test_a_long_summary_fits_one_message(scene):
    conn, flows, runner, _, _ = scene
    wid = approved(flows, [{"kind": "label", "text": "Receipt"}, {"kind": "summary", "on": "06-01"}])
    for n in range(60):
        add(conn, f"x{n}")
        tagged(conn, f"x{n}", wid, "2027-03-01T10:00:00Z", f"Pharmacy receipt number {n} " + "x" * 70)
    assert runner.summaries("2027-06-01") == 1
    assert len(outbound(conn)[0][2]["text"]) <= 4096


def test_a_summary_missed_by_a_downtime_comes_within_a_week(scene):
    _, flows, runner, _, _ = scene
    approved(flows, [{"kind": "label", "text": "Receipt"}, {"kind": "summary", "on": "06-01"}])
    assert runner.summaries("2027-05-31") == 0
    assert runner.summaries("2027-06-04") == 1  # Core was down on its day
    assert runner.summaries("2027-06-05") == 0
    approved(flows, [{"kind": "label", "text": "Other"}, {"kind": "summary", "on": "05-01"}], name="other")
    assert runner.summaries("2027-06-06") == 0  # a month late is no catch-up: it would come out of the blue
