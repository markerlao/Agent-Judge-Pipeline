import json
import threading
from types import SimpleNamespace

import pytest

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
    assert result["call"] is llm.calls[0]
    prompt = llm.client.models.prompts[0]
    for wanted in ("the task", "A, B", "do A", "150 words"):
        assert wanted in prompt


def test_worker_exception():
    result = Worker(make_llm(fail="A")).answer("t", {"title": "A", "instruction": "a"}, ["A"])
    assert not result["ok"]
    assert result["text"] == ""
    assert result["error"] == "BadRequest: boom"
    assert result["call"] is None


def test_worker_blank_text():
    result = Worker(make_llm(blank="A")).answer("t", {"title": "A", "instruction": "a"}, ["A"])
    assert not result["ok"]
    assert result["error"] == "empty answer"
    assert result["call"] is not None


def test_synthesize_orders_and_skips_failures():
    parts = [{"title": title} for title in "ABC"]
    results = [
        {"index": 2, "ok": True, "text": "third"},
        {"index": 1, "ok": False, "text": ""},
        {"index": 0, "ok": True, "text": "first"},
    ]
    assert synthesize(parts, results) == ("## A\n\nfirst\n\n## C\n\nthird", 2)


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
