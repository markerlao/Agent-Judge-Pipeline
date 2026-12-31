import json
from types import SimpleNamespace

import pytest
from test_graph import PLANNER_MARKER, BadRequest, FakeModels, make_plan

from agentjudge.graph import AgentPipeline
from agentjudge.llm import GeminiClient
from agentjudge.run import (
    PipelineRunner,
    format_record,
    main,
    summarize,
    wilson_interval,
)


class PlannerFailsOn(FakeModels):
    def generate_content(self, model, contents):
        if PLANNER_MARKER in contents and "bad task" in contents:
            raise BadRequest("no")
        return super().generate_content(model, contents)


def test_runner_keeps_going_after_an_error(capsys):
    client = SimpleNamespace(models=PlannerFailsOn(make_plan("A", "B")))
    runner = PipelineRunner(AgentPipeline(GeminiClient(client=client)))
    records = runner.run_all(
        [
            {"id": "t1", "category": "plan", "prompt": "good task"},
            {"id": "t2", "category": "plan", "prompt": "bad task"},
            {"id": "t3", "category": "plan", "prompt": "good task"},
        ]
    )
    assert records[1] == {"task_id": "t2", "category": "plan", "error": "BadRequest: no"}
    assert records[0]["parts_done"] == records[2]["parts_done"] == 2
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("t1 plan parts=2/2 ")
    assert lines[0].endswith(" judge=4/5 pass")
    assert lines[1] == "t2 plan error BadRequest: no"


def make_record(category, total, done, seconds, cost, plan_ok=True):
    results = [{"ok": index < done} for index in range(total)]
    return {
        "category": category,
        "plan_ok": plan_ok,
        "parts_total": total,
        "parts_done": done,
        "results": results,
        "seconds": seconds,
        "cost_usd": cost,
        "input_tokens": 100 * total,
        "output_tokens": 10 * total,
    }


def test_summarize():
    records = [
        make_record("explain", 3, 3, 1.0, 0.001),
        make_record("explain", 3, 2, 2.0, 0.002),
        make_record("plan", 1, 1, 6.0, 0.003, plan_ok=False),
        {"task_id": "t4", "category": "diagnose", "error": "X: y"},
    ]
    assert summarize(records) == {
        "tasks": 4,
        "tasks_errored": 1,
        "plan_fallbacks": 1,
        "parts_mean": 2.33,
        "parts_min": 1,
        "parts_max": 3,
        "parts_hist": {"1": 1, "3": 2},
        "worker_calls": 7,
        "worker_failures": 1,
        "all_parts_done": 2,
        "seconds_median": 2.0,
        "seconds_p95": 5.6,
        "cost_total_usd": 0.006,
        "cost_per_task_usd": 0.002,
        "tokens_in_mean": 233.33,
        "tokens_out_mean": 23.33,
        # none of these records has a judge key, like runs from before the judge
        "judged": 0,
        "judge_failures": 0,
        "judge_pass": 0,
        "judge_pass_rate": None,
        "judge_pass_ci": None,
        "judge_overall_mean": None,
        "judge_overall_hist": {},
        "judge_cost_per_task_usd": None,
        "calls_with_retries": 0,
        "retries_total": 0,
        "by_category": {
            "explain": {
                "tasks": 2,
                "parts_mean": 3,
                "seconds_median": 1.5,
                "judge_pass_rate": None,
            },
            "plan": {"tasks": 1, "parts_mean": 1, "seconds_median": 6.0, "judge_pass_rate": None},
        },
    }


def judged_record(category, ok, overall=None, passed=None, retries=(0,)):
    record = make_record(category, 2, 2, 1.0, 0.001)
    record["judge"] = {"ok": ok, "overall": overall, "pass": passed}
    record["judge_cost_usd"] = 0.0002
    record["calls"] = [{"retries": count} for count in retries]
    return record


def test_summarize_judge_fields():
    records = [
        judged_record("explain", True, 5, True, retries=(2, 0, 1)),
        judged_record("explain", True, 3, False),
        judged_record("plan", True, 5, True),
        judged_record("diagnose", False),
        make_record("plan", 2, 2, 1.0, 0.001),
    ]
    summary = summarize(records)
    assert summary["judged"] == 3
    assert summary["judge_failures"] == 1
    assert summary["judge_pass"] == 2
    assert summary["judge_pass_rate"] == 0.667
    assert summary["judge_pass_ci"] == [0.208, 0.939]
    assert summary["judge_overall_mean"] == 4.33
    assert list(summary["judge_overall_hist"].items()) == [("3", 1), ("5", 2)]
    assert summary["judge_cost_per_task_usd"] == 0.0002
    assert summary["calls_with_retries"] == 2
    assert summary["retries_total"] == 3
    assert summary["by_category"]["explain"]["judge_pass_rate"] == 0.5
    assert summary["by_category"]["plan"]["judge_pass_rate"] == 1.0
    assert summary["by_category"]["diagnose"]["judge_pass_rate"] is None


def test_format_record_judge_error():
    record = judged_record("plan", False)
    record["task_id"] = "t1"
    assert format_record(record).endswith(" judge=error")


@pytest.mark.parametrize(
    "successes, low, high", [(0, 0.0, 0.278), (5, 0.237, 0.763), (10, 0.722, 1.0)]
)
def test_wilson_interval(successes, low, high):
    assert wilson_interval(successes, 10) == pytest.approx([low, high], abs=0.001)


def test_wilson_interval_nothing_judged():
    assert wilson_interval(0, 0) is None


def test_summarize_single_and_all_errored():
    assert summarize([make_record("plan", 2, 2, 4.0, 0.1)])["seconds_p95"] == 4.0
    summary = summarize([{"task_id": "t1", "category": "plan", "error": "X: y"}])
    assert summary["tasks_errored"] == 1
    assert summary["seconds_median"] is None


def test_main_writes_both_files(tmp_path):
    client = SimpleNamespace(models=FakeModels(make_plan("Ünï", "B")))
    out = tmp_path / "new" / "runs.jsonl"
    summary = tmp_path / "other" / "summary.json"
    main(["--tasks", "t001,t002", "--out", str(out), "--summary", str(summary)], client=client)

    text = out.read_text(encoding="utf-8")
    assert "Ünï" in text
    assert [json.loads(line)["task_id"] for line in text.splitlines()] == ["t001", "t002"]
    assert json.loads(summary.read_text(encoding="utf-8"))["tasks"] == 2


def test_main_limit(tmp_path):
    client = SimpleNamespace(models=FakeModels(make_plan("A", "B")))
    out = tmp_path / "runs.jsonl"
    main(["--limit", "3", "--out", str(out), "--summary", str(tmp_path / "s.json")], client=client)
    assert len(out.read_text(encoding="utf-8").splitlines()) == 3


class AlwaysFails:
    def generate_content(self, model, contents):
        raise BadRequest("bad key")


def test_main_fails_when_every_task_errored(tmp_path):
    client = SimpleNamespace(models=AlwaysFails())
    out = tmp_path / "runs.jsonl"
    try:
        main(
            ["--limit", "2", "--out", str(out), "--summary", str(tmp_path / "s.json")],
            client=client,
        )
    except SystemExit as error:
        assert str(error) == "every task errored"
    else:
        raise AssertionError("expected SystemExit")
