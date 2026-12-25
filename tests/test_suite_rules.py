"""How the suite itself runs (#71): in parallel, except the live suites, which run alone."""

import os

import pytest

from helpers import LIVE_SUITES, live_suite_refusal, silent_hang


def test_the_live_suites_refuse_to_run_in_parallel():
    """The readers suite runs alone. The gateway suite may run on up to four workers (the owner, 2026-12-05: about nine
    minutes instead of 25); every test has its own launchd label, ports and folders. More would starve the gateways."""
    live = {"KLEPA_TEST_RUNTIME": "/runtime"}
    assert live_suite_refusal(live, "auto")
    assert live_suite_refusal(live, 5)
    assert live_suite_refusal(live, 4) is None
    assert live_suite_refusal(live, 2) is None
    assert live_suite_refusal({"KLEPA_TEST_PROCESSORS": "/model.bin"}, 4)
    assert live_suite_refusal({**live, "KLEPA_TEST_PROCESSORS": "/model.bin"}, 2)
    assert live_suite_refusal({**live, "KLEPA_TEST_BESIDE": "1"}, 3)
    assert live_suite_refusal({**live, "KLEPA_TEST_BESIDE": "1"}, 2) is None
    assert live_suite_refusal(live, 0) is None
    assert live_suite_refusal(live, None) is None
    assert live_suite_refusal({}, "auto") is None
    assert live_suite_refusal({"KLEPA_TEST_RUNTIME": ""}, "auto") is None


def test_a_plain_test_that_passed_after_minutes_fails():
    """#566: a wait nobody noticed passed after 300 s in most CI runs, and only the run's length showed it."""
    assert "301 s" in silent_hang({}, 301.0)
    assert silent_hang({}, 40.0) is None
    assert silent_hang({"KLEPA_TEST_RUNTIME": "/runtime"}, 301.0) is None  # a gateway takes its time
    assert silent_hang({"KLEPA_TEST_PROCESSORS": "/readers"}, 301.0) is None


def test_agents_a_live_run_left_behind_fail_the_run():
    """The check that no test's gateway agent stays loaded runs once every worker is done, not as a test that would
    see its neighbours' agents. Another run beside this one keeps its own."""
    from helpers import agents_left_behind, agents_of_run

    mine, anothers = f"{agents_of_run()}ab12cd34", "klepa.gateway.test-another-ab12cd34"
    listed = f"123\t0\t{mine}\n-\t0\tklepa.core\n9\t0\t{anothers}\n"
    assert agents_left_behind(listed) == [mine]
    assert agents_left_behind(listed, "klepa.gateway.test-") == [mine, anothers]
    assert agents_left_behind("-\t0\tklepa.core\n-\t0\tklepa.gateway\n") == []


def test_the_live_smoke_set_is_the_gateways_basics():
    """The owner, 2026-12-05: a host change runs its own live tests and this set (`-m smoke`, a few minutes); the whole
    live suite, some 27 minutes, runs at a stage's end."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parent / "test_gateway_live.py").read_text())
    marked = {
        node.name
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
        and any(ast.unparse(decorator) == "pytest.mark.smoke" for decorator in node.decorator_list)
    }
    assert marked == {
        "test_the_real_gateway_passes_the_gate_and_answers_with_cores_text",
        "test_the_model_has_only_cores_tools",
        "test_core_restarts_while_its_gateway_runs",
        "test_a_persons_text_reaches_the_model_with_cores_instruction",
        "test_the_model_finds_a_stored_file_through_cores_signed_tool",
        # #494 part C: a member's flush, their recall, another member's isolation and what OpenClaw stored
        "test_g8_a_flush_writes_a_note_that_a_fresh_session_of_the_member_finds_and_another_member_does_not",
        # #442: a model refusal at the gate, in channel mode like the rest
        "test_a_model_that_refuses_the_token_stops_the_host_with_an_alert",
    }


@pytest.mark.skipif(any(os.environ.get(name) for name in LIVE_SUITES), reason="the live suites keep the flushes")
def test_a_plain_test_never_waits_for_the_disk(tmp_path):
    """#478: a flush through the disk's own cache guards against a power cut, which no test here can make."""
    from klepa_core import db, durable, journal, snapshot

    for module in (db, journal):  # the name itself, and a module that imported it
        assert module.connect(tmp_path / f"{module.__name__}.db").execute("PRAGMA synchronous").fetchone()[0] == 0
    assert {module.full_fsync.__module__ for module in (durable, snapshot)} == {"conftest"}


@pytest.mark.flushes
def test_a_test_of_the_flushes_themselves_has_the_real_ones(tmp_path):
    from klepa_core import db, durable, journal, snapshot

    for module in (db, journal):
        assert module.connect(tmp_path / f"{module.__name__}.db").execute("PRAGMA synchronous").fetchone()[0] == 2
    assert {module.full_fsync.__module__ for module in (durable, snapshot)} == {"klepa_core.durable"}
