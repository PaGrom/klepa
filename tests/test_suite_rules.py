"""How the suite itself runs (#71): in parallel, except the live suites, which run alone."""

from helpers import live_suite_refusal


def test_the_live_suites_refuse_to_run_in_parallel():
    live = {"KLEPA_TEST_RUNTIME": "/runtime"}
    assert live_suite_refusal(live, "auto")
    assert live_suite_refusal({"KLEPA_TEST_PROCESSORS": "/model.bin"}, 4)
    assert live_suite_refusal(live, 0) is None
    assert live_suite_refusal(live, None) is None
    assert live_suite_refusal({}, "auto") is None
    assert live_suite_refusal({"KLEPA_TEST_RUNTIME": ""}, "auto") is None


def test_the_live_smoke_set_is_the_gateways_basics():
    """The owner, 2026-12-05: a host change runs its own live tests and this set (`-m smoke`, a few minutes); the whole
    live suite, some 25 minutes, runs at a stage's end."""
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
    }
