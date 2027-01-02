import json
import threading
from types import SimpleNamespace

import pytest

from agentjudge.faults import FaultInjector
from agentjudge.graph import MAX_PARTS, AgentPipeline, Planner, Worker, synthesize
from agentjudge.llm import GeminiClient

# only the planner prompt asks for this shape, so the fake can tell the two apart
PLANNER_MARKER = '{"parts":'
USAGE = SimpleNamespace(prompt_token_count=10, candidates_token_count=4, thoughts_token_count=1)
TASK = {"id": "t001", "category": "explain", "prompt": "Explain DNS."}
# only the judge prompt asks for an overall score
JUDGE_MARKER = '"overall":'
VERDICT = {"reason": "fine", "coverage": 4, "correctness": 5, "clarity": 4, "overall": 4}
VERDICT_REPLY = json.dumps({**VERDICT, "pass": True})


class BadRequest(Exception):
    # 400 so the client gives up straight away instead of sleeping between retries
    code = 400


def make_plan(*titles):
    return json.dumps({"parts": [{"title": t, "instruction": f"cover {t}"} for t in titles]})


class FakeModels:
    def __init__(self, plan, fail=None, blank=None, barrier=None, judge=VERDICT_REPLY):
        self.plan = plan
        self.judge = judge
        self.fail = fail
        self.blank = blank
        self.barrier = barrier
        self.prompts = []

    def generate_content(self, model, contents):
        self.prompts.append(contents)
        if PLANNER_MARKER in contents:
            return SimpleNamespace(text=self.plan, usage_metadata=USAGE)
        if JUDGE_MARKER in contents:
            return SimpleNamespace(text=self.judge, usage_metadata=USAGE)
        if self.barrier:
            self.barrier.wait()
        title = contents.split("Your section: ")[1].splitlines()[0]
        if title == self.fail:
            raise BadRequest("boom")
        text = "   " if title == self.blank else f"text about {title}"
        return SimpleNamespace(text=text, usage_metadata=USAGE)


def make_llm(plan="", **options):
    return GeminiClient(client=SimpleNamespace(models=FakeModels(plan, **options)))


@pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```"])
def test_planner_valid_plan(wrap):
    llm = make_llm(wrap.replace("{}", make_plan(" A ", "B")))
    parts, plan_ok, call, raw = Planner(llm).plan("task")
    assert [part["title"] for part in parts] == ["A", "B"]
    assert plan_ok
    assert raw is None
    assert call["input_tokens"] == 10


@pytest.mark.parametrize(
    "reply",
    [
        "{broken",
        "[1, 2]",
        '{"parts": "A"}',
        make_plan("only one"),
        make_plan("A", "  "),
        '{"parts": [1, {"title": "A"}, {"title": 2, "instruction": "x"}]}',
    ],
)
def test_planner_falls_back(reply):
    llm = make_llm(reply)
    parts, plan_ok, call, raw = Planner(llm).plan("the task")
    assert raw == reply
    assert parts == [{"title": "Answer", "instruction": "the task"}]
    assert not plan_ok
    assert llm.calls == [call]


def test_planner_cuts_long_raw_reply():
    _, _, _, raw = Planner(make_llm("x" * 3000)).plan("task")
    assert raw == "x" * 2000


def test_planner_trims_extra_parts():
    parts, plan_ok, _, _ = Planner(make_llm(make_plan(*"ABCDEFG"))).plan("task")
    assert [part["title"] for part in parts] == list("ABCDE")
    assert len(parts) == MAX_PARTS
    assert plan_ok


def test_planner_drops_blank_titles():
    parts, plan_ok, _, _ = Planner(make_llm(make_plan("A", " ", "B"))).plan("task")
    assert [part["title"] for part in parts] == ["A", "B"]
    assert plan_ok


def test_worker_success():
    llm = make_llm()
    result = Worker(llm).answer("the task", {"title": "A", "instruction": "do A"}, ["A", "B"])
    assert result["ok"]
    assert result["text"] == "text about A"
    assert result["error"] is None
    assert result["calls"] == llm.calls
    assert result["attempts"] == 1
    assert not result["recovered"]
    prompt = llm.client.models.prompts[0]
    for wanted in ("the task", "A, B", "do A", "150 words"):
        assert wanted in prompt


def test_worker_exception():
    result = Worker(make_llm(fail="A")).answer("t", {"title": "A", "instruction": "a"}, ["A"])
    assert not result["ok"]
    assert result["text"] == ""
    assert result["error"] == "BadRequest: boom"
    assert result["calls"] == []


def test_worker_blank_text():
    result = Worker(make_llm(blank="A")).answer("t", {"title": "A", "instruction": "a"}, ["A"])
    assert not result["ok"]
    assert result["error"] == "empty answer"
    assert len(result["calls"]) == 1


def test_synthesize_orders_and_skips_failures():
    parts = [{"title": title} for title in "ABC"]
    results = [
        {"index": 2, "ok": True, "text": "third"},
        {"index": 1, "ok": False, "text": ""},
        {"index": 0, "ok": True, "text": "first"},
    ]
    assert synthesize(parts, results) == (
        "## A\n\nfirst\n\n## C\n\nthird\n\n_Missing sections: B (the worker failed)._",
        2,
        ["B"],
    )


def test_synthesize_all_failed():
    parts = [{"title": "A"}, {"title": "B"}]
    results = [{"index": 1, "ok": False, "text": ""}, {"index": 0, "ok": False, "text": ""}]
    assert synthesize(parts, results) == ("", 0, ["A", "B"])


def test_pipeline():
    record = AgentPipeline(make_llm(make_plan("A", "B", "C"))).run(TASK)
    assert record["llm_calls"] == 5
    assert record["parts"] == ["A", "B", "C"]
    assert record["parts_total"] == record["parts_done"] == 3
    assert [result["index"] for result in record["results"]] == [0, 1, 2]
    assert record["answer"] == (
        "## A\n\ntext about A\n\n## B\n\ntext about B\n\n## C\n\ntext about C"
    )
    assert record["input_tokens"] == 50
    assert record["output_tokens"] == 20
    assert record["thinking_tokens"] == 5
    assert record["cost_usd"] == pytest.approx(5 * (10 * 0.30 + 5 * 2.50) / 1e6)
    assert record["seconds"] >= 0
    assert sorted(call["node"] for call in record["calls"]) == ["judge", "planner"] + ["worker"] * 3
    assert record["judge"]["ok"]
    assert record["judge"]["overall"] == 4
    assert record["judge_cost_usd"] == pytest.approx((10 * 0.30 + 5 * 2.50) / 1e6)
    assert record["plan_raw"] is None
    assert record["retries"] == 0


def test_judge_sees_the_synthesized_answer():
    llm = make_llm(make_plan("A", "B"))
    record = AgentPipeline(llm).run(TASK)
    assert record["answer"] in llm.client.models.prompts[-1]


def test_pipeline_survives_a_failed_worker():
    record = AgentPipeline(make_llm(make_plan("A", "B", "C"), fail="B")).run(TASK)
    assert record["parts_done"] == 2
    assert record["llm_calls"] == 4
    assert "## B" not in record["answer"]
    assert "## A" in record["answer"] and "## C" in record["answer"]


def test_pipeline_fallback_uses_one_worker():
    llm = make_llm("not json")
    record = AgentPipeline(llm).run(TASK)
    assert not record["plan_ok"]
    assert record["plan_raw"] == "not json"
    assert record["llm_calls"] == 3
    assert len(llm.client.models.prompts) == 3
    assert record["answer"] == "## Answer\n\ntext about Answer"


def test_workers_run_in_parallel():
    # every worker has to be waiting at once, one at a time would break the barrier
    barrier = threading.Barrier(3, timeout=5)
    record = AgentPipeline(make_llm(make_plan("A", "B", "C"), barrier=barrier)).run(TASK)
    assert record["parts_done"] == 3


class FailsAttempts:
    # fails the given attempt numbers, for every key except the spared ones
    def __init__(self, attempts, keys=None):
        self.attempts = attempts
        self.keys = keys

    def should_fail(self, task_id, key, attempt):
        return (self.keys is None or key in self.keys) and attempt in self.attempts


PART = {"title": "A", "instruction": "a"}


def test_worker_injected_failure_makes_no_call():
    llm = make_llm()
    result = Worker(llm, faults=FailsAttempts([0])).answer("t", PART, ["A"])
    assert not result["ok"]
    assert result["error"] == "InjectedFailure: injected"
    assert result["injected"] == 1
    assert llm.client.models.prompts == []


def test_worker_retry_recovers():
    llm = make_llm()
    result = Worker(llm, faults=FailsAttempts([0]), retries=2).answer("t", PART, ["A"])
    assert result["ok"] and result["recovered"]
    assert result["attempts"] == 2
    assert result["injected"] == 1
    assert result["error"] is None
    assert len(result["calls"]) == 1


def test_worker_retries_run_out():
    result = Worker(make_llm(), faults=FaultInjector(1), retries=2).answer("t", PART, ["A"])
    assert not result["ok"] and not result["recovered"]
    assert result["attempts"] == result["injected"] == 3
    assert result["error"] == "InjectedFailure: injected"
    assert result["calls"] == []


class Timeout(Exception):
    pass


class FailsFirstCall(FakeModels):
    def __init__(self, plan, error):
        super().__init__(plan)
        self.error = error

    def generate_content(self, model, contents):
        if not self.prompts:
            self.prompts.append(contents)
            raise self.error
        return super().generate_content(model, contents)


def test_worker_retries_a_real_exception():
    # retries=0 so the client hands the error straight to the worker
    models = FailsFirstCall("", Timeout("slow"))
    llm = GeminiClient(client=SimpleNamespace(models=models), retries=0)
    result = Worker(llm, retries=1).answer("t", PART, ["A"])
    assert result["ok"] and result["recovered"]
    assert result["attempts"] == 2
    assert result["injected"] == 0


def test_worker_gives_up_on_a_4xx():
    llm = GeminiClient(client=SimpleNamespace(models=FailsFirstCall("", BadRequest("bad key"))))
    result = Worker(llm, retries=2).answer("t", PART, ["A"])
    assert not result["ok"]
    assert result["attempts"] == 1
    assert result["error"] == "BadRequest: bad key"


def run_pipeline(llm=None, **options):
    llm = llm or make_llm(make_plan("A", "B", "C"))
    return AgentPipeline(llm, **options).run(TASK)


def test_pipeline_all_failed_without_recovery():
    llm = make_llm(make_plan("A", "B", "C"))
    record = run_pipeline(llm, faults=FaultInjector(1), worker_retries=0, use_fallback=False)
    assert record["status"] == "failed"
    assert record["answer"] == ""
    assert not record["fallback_used"]
    assert record["parts_missing"] == ["A", "B", "C"]
    assert record["attempts_total"] == record["injected_total"] == 3
    # only the planner got through, an empty answer isn't sent to the judge
    assert len(llm.client.models.prompts) == 1
    assert record["judge"]["pass"] is False


def test_pipeline_all_failed_with_recovery():
    record = run_pipeline(faults=FaultInjector(1))
    assert record["fallback_used"]
    assert record["status"] == "failed"
    assert record["answer"] == ""
    # three parts and the fallback, three attempts each
    assert record["attempts_total"] == record["injected_total"] == 12


def test_pipeline_fallback_answers():
    record = run_pipeline(faults=FailsAttempts([0, 1, 2], keys=[0, 1, 2]))
    assert record["status"] == "fallback"
    assert record["fallback_used"]
    assert record["answer"] == "## Answer\n\ntext about Answer"
    assert record["parts_done"] == 0
    assert [call["node"] for call in record["calls"]] == ["planner", "fallback", "judge"]
    assert record["attempts_total"] == 10


def test_pipeline_failed_fallback_keeps_the_partial_answer():
    record = run_pipeline(faults=FailsAttempts([0, 1, 2], keys=[0, 1, "fallback"]))
    assert record["fallback_used"]
    assert record["status"] == "partial"
    assert record["answer"].startswith("## C\n\ntext about C")


def test_pipeline_one_missing_part_is_partial():
    record = run_pipeline(faults=FailsAttempts([0, 1, 2], keys=[1]))
    assert record["status"] == "partial"
    assert not record["fallback_used"]
    assert record["parts_missing"] == ["B"]
    assert record["answer"].endswith("\n\n_Missing sections: B (the worker failed)._")


def test_pipeline_retries_recover_every_part():
    record = run_pipeline(faults=FailsAttempts([0]))
    assert record["status"] == "complete"
    assert record["parts_recovered"] == 3
    assert record["attempts_total"] == 6
    assert record["injected_total"] == 3
    assert record["results"][0]["recovered"]
    assert "calls" not in record["results"][0]


def test_pipeline_same_seed_same_statuses():
    def statuses():
        pipeline = AgentPipeline(
            make_llm(make_plan("A", "B", "C")), faults=FaultInjector(0.6, 7), worker_retries=1
        )
        return [pipeline.run({**TASK, "id": f"t{i}"})["status"] for i in range(20)]

    first = statuses()
    assert first == statuses()
    assert len(set(first)) > 1


def test_worker_stops_on_daily_quota():
    class DailyQuota(Exception):
        code = 429

    class OutOfQuota:
        def generate_call(self, prompt):
            raise DailyQuota("GenerateRequestsPerDayPerProjectPerModel-FreeTier")

    result = Worker(OutOfQuota(), retries=2).answer("task", PART, ["A"])
    assert result["attempts"] == 1
    assert not result["ok"]
