"""Terminal evaluation summary formatting (mock trials only)."""

from shopping_agent.contracts import TrialResult
from shopping_agent.eval.metrics import FailureCategory
from shopping_agent.eval.report import (
    summarize,
    common_failure_issue,
    format_run_summary,
    format_trial_line,
    markdown_report,
    print_answer_line,
    print_progress,
)


def trial(**overrides) -> TrialResult:
    base = dict(
        task_id="demo_task",
        agent_name="claude",
        model_id=None,
        prompt_id=None,
        trial_number=1,
        mode="api",
        selected_product_ids=[],
        response_text="Trial failed.",
        constraints_satisfied=0,
        total_constraints=1,
        tool_calls=2,
        duration_seconds=0.4,
        termination_reason="unrecoverable_failure",
        is_successful=False,
        difficulty="easy",
        expected_kind="product",
        error="JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
    )
    base.update(overrides)
    return TrialResult(**base)


def test_format_trial_line_marks_pass_and_fail():
    passed = trial(
        task_id="nl_cheapest_waterproof_jacket_m",
        is_successful=True,
        termination_reason="completed",
        error=None,
        response_text="ok",
        selected_product_ids=["ridge-shell"],
    )
    failed = trial(task_id="price_hike_recover_to_alternative", difficulty="hard")
    assert format_trial_line(passed) == "PASS  nl_cheapest_waterproof_jacket_m [easy]"
    assert format_trial_line(failed).startswith("FAIL  price_hike_recover_to_alternative [hard]")
    assert "JSONDecodeError" in format_trial_line(failed)


def test_progress_output_is_compact_and_finishes_with_newline():
    import io

    stream = io.StringIO()
    print_progress(1, 2, trial(), stream=stream)
    print_progress(2, 2, trial(is_successful=True), stream=stream)
    output = stream.getvalue()
    assert output.count("Benchmark progress:") == 2
    assert "1/2 trials (FAIL: demo_task)" in output
    assert output.endswith("2/2 trials (PASS: demo_task)\n")


def test_answer_line_shows_selection_and_response():
    import io

    stream = io.StringIO()
    result = trial(
        task_id="price_hike_recover_to_alternative",
        is_successful=True,
        termination_reason="completed",
        selected_product_ids=["cove-shell"],
        response_text="Selected Cove Shell.\nIt is $109.",
        error=None,
    )
    print_answer_line(result, stream=stream)
    assert stream.getvalue() == (
        "PASS price_hike_recover_to_alternative: completed; "
        "selected=cove-shell; Selected Cove Shell. It is $109.\n"
    )


def test_format_run_summary_score_and_common_failure():
    records = [
        trial(task_id="a"),
        trial(task_id="b", difficulty="medium"),
        trial(
            task_id="c",
            difficulty="hard",
            error="ValueError: rules pilot requires structured Surface A input",
        ),
        trial(
            task_id="d",
            is_successful=True,
            termination_reason="completed",
            error=None,
            response_text="ok",
            selected_product_ids=["x"],
            difficulty="easy",
        ),
    ]
    text = format_run_summary(records)
    assert "PASS  d [easy]" in text
    assert text.count("FAIL") == 3
    assert "Score: 1/4 (25%)" in text
    # One label per failure: the category leads, and the count is the category's count,
    # so the terminal line agrees with failure_categories in the JSON summary.
    assert (
        "Common failure (3/3 failed): unrecoverable_failure: "
        "JSONDecodeError: Expecting value: line 1 column 1 (char 0)"
    ) in text
    assert common_failure_issue(records)[1] == 3
    assert summarize(records)["overall"]["failure_categories"] == {"unrecoverable_failure": 3}
    issue = common_failure_issue(records)[0]
    assert issue.startswith(FailureCategory.UNRECOVERABLE_FAILURE.value)


def test_common_failure_count_matches_the_category_counts():
    """Two errors in one category are one failure group, not two."""
    records = [
        trial(task_id="a"),
        trial(task_id="b", error="ValueError: other failure text"),
        trial(task_id="c", termination_reason="timeout", error="trial timed out"),
    ]
    summary = summarize(records)["overall"]
    issue, count = common_failure_issue(records)
    assert issue.startswith("unrecoverable_failure: ")
    assert count == summary["failure_categories"]["unrecoverable_failure"] == 2
    assert summary["failure_categories"] == {"unrecoverable_failure": 2, "timeout": 1}


def test_markdown_tool_call_split_is_stable():
    records = [
        trial(
            task_id="a",
            is_successful=True,
            termination_reason="completed",
            error=None,
            tool_trace=[{"sequence": 1, "purpose": "verification"},
                        {"sequence": 2, "purpose": "agent"}],
        )
    ]
    text = markdown_report(records)
    assert "- Tool calls by purpose: `agent` 1, `verification` 1" in text


def test_duration_percentiles_are_taken_from_trial_durations():
    records = [
        trial(duration_seconds=1.0, tool_calls=9),
        trial(duration_seconds=2.0, tool_calls=1),
        trial(duration_seconds=3.0, tool_calls=1),
        trial(duration_seconds=4.0, tool_calls=1),
    ]
    overall = summarize(records)["overall"]
    assert overall["median_duration_seconds"] == 2.5
    assert overall["p95_duration_seconds"] == 4.0
    assert overall["median_tool_calls"] == 1


def test_all_pass_summary():
    records = [
        trial(
            task_id="ok",
            is_successful=True,
            termination_reason="completed",
            error=None,
            response_text="ok",
            selected_product_ids=["x"],
        )
    ]
    text = format_run_summary(records)
    assert "Score: 1/1 (100%)" in text
    assert "All trials passed." in text
    assert common_failure_issue(records) is None
