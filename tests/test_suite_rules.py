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
