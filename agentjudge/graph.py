import operator
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from agentjudge.faults import InjectedFailure
from agentjudge.judge import Judge
from agentjudge.llm import call_cost, is_daily_quota, parse_json

MIN_PARTS = 2
MAX_PARTS = 5
WORKER_WORD_LIMIT = 150
PLAN_RAW_LIMIT = 2000

PLANNER_PROMPT = """Split the task below into {min_parts} to {max_parts} parts that together \
answer it without overlapping. Keep titles short.
Reply with JSON only, shaped like this:
{{"parts": [{{"title": "...", "instruction": "..."}}]}}

Task: {task}"""

WORKER_PROMPT = """You are writing one section of a longer answer.

Full task, for context: {task}

All the sections: {titles}
Other writers cover the other sections, so don't repeat them.

Your section: {title}
What to cover: {instruction}

Write only your section, at most {limit} words, with no heading."""


class Planner:
    def __init__(self, llm):
        self.llm = llm

    def plan(self, task_prompt):
        prompt = PLANNER_PROMPT.format(min_parts=MIN_PARTS, max_parts=MAX_PARTS, task=task_prompt)
        raw, call = self.llm.generate_call(prompt)
        try:
            data = parse_json(raw)
        except ValueError:
            data = None
        parts = self.clean(data)
        if len(parts) < MIN_PARTS:
            # a bad plan still gets an answer, just from one worker doing the whole task
            fallback = [{"title": "Answer", "instruction": task_prompt}]
            # keep the reply so a broken plan can be debugged later
            return fallback, False, call, raw[:PLAN_RAW_LIMIT]
        return parts, True, call, None

    def clean(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("parts"), list):
            return []
        parts = []
        for item in data["parts"]:
            if not isinstance(item, dict):
                continue
            title = item.get("title")
            instruction = item.get("instruction")
            if not isinstance(title, str) or not isinstance(instruction, str):
                continue
            if title.strip() and instruction.strip():
                parts.append({"title": title.strip(), "instruction": instruction.strip()})
        return parts[:MAX_PARTS]


class Worker:
    def __init__(self, llm, faults=None, retries=0):
        self.llm = llm
        self.faults = faults
        self.retries = retries

    def answer(self, task_prompt, part, all_titles, task_id="", key=0):
        prompt = WORKER_PROMPT.format(
            task=task_prompt,
            titles=", ".join(all_titles),
            title=part["title"],
            instruction=part["instruction"],
            limit=WORKER_WORD_LIMIT,
        )
        result = {
            "title": part["title"],
            "text": "",
            "ok": False,
            "error": None,
            "calls": [],
            "attempts": 0,
            "injected": 0,
            "recovered": False,
        }
        # no sleep between attempts, the client already waits on 429s
        for attempt in range(self.retries + 1):
            result["attempts"] += 1
            try:
                if self.faults and self.faults.should_fail(task_id, key, attempt):
                    # raised before the call, so a fake failure costs nothing
                    result["injected"] += 1
                    raise InjectedFailure("injected")
                text, call = self.llm.generate_call(prompt)
            except Exception as error:  # noqa: BLE001
                # one failed part shouldn't crash the whole run
                result["error"] = f"{type(error).__name__}: {error}"
                # a bad key or a 404 fails every attempt the same way, don't burn retries on it
                code = getattr(error, "code", None)
                if code and 400 <= code < 500 and code != 429:
                    break
                if code == 429 and is_daily_quota(error):
                    break
                continue
            result["calls"].append(call)
            if not text.strip():
                result["error"] = "empty answer"
                continue
            result.update(text=text.strip(), ok=True, error=None, recovered=attempt > 0)
            break
        return result


# no llm call here: cheap, deterministic, and the judge scores content not prose stitching
def synthesize(parts, results):
    sections = []
    missing = []
    # workers finish in any order, sort so sections match the plan
    for result in sorted(results, key=lambda r: r["index"]):
        title = parts[result["index"]]["title"]
        if result["ok"]:
            sections.append(f"## {title}\n\n{result['text']}")
        else:
            missing.append(title)
    parts_done = len(sections)
    # say what's missing so the reader and the judge can see the gap
    if sections and missing:
        sections.append(f"_Missing sections: {', '.join(missing)} (the worker failed)._")
    return "\n\n".join(sections), parts_done, missing


# the one place with types: langgraph needs the Annotated reducers to merge parallel results
class PipelineState(TypedDict):
    task_id: str
    prompt: str
    parts: list
    plan_ok: bool
    plan_raw: str
    results: Annotated[list, operator.add]
    calls: Annotated[list, operator.add]
    answer: str
    parts_done: int
    parts_missing: list
    status: str
    fallback_used: bool
    fallback_result: dict
    judge: dict


class AgentPipeline:
    def __init__(self, llm, max_concurrency=5, faults=None, worker_retries=2, use_fallback=True):
        self.planner = Planner(llm)
        self.worker = Worker(llm, faults=faults, retries=worker_retries)
        self.use_fallback = use_fallback
        self.judge = Judge(llm)
        self.max_concurrency = max_concurrency
        self.graph = self.build_graph()

    def build_graph(self):
        builder = StateGraph(PipelineState)
        builder.add_node("planner", self.plan_node)
        builder.add_node("worker", self.worker_node)
        builder.add_node("synthesizer", self.synthesizer_node)
        builder.add_node("fallback", self.fallback_node)
        builder.add_node("judge", self.judge_node)
        builder.add_edge(START, "planner")
        builder.add_conditional_edges("planner", self.fan_out, ["worker"])
        builder.add_edge("worker", "synthesizer")
        builder.add_conditional_edges("synthesizer", self.route, ["fallback", "judge"])
        builder.add_edge("fallback", "judge")
        builder.add_edge("judge", END)
        return builder.compile()

    def plan_node(self, state):
        parts, plan_ok, call, raw = self.planner.plan(state["prompt"])
        calls = [{"node": "planner", **call}]
        return {"parts": parts, "plan_ok": plan_ok, "plan_raw": raw, "calls": calls}

    def fan_out(self, state):
        titles = [part["title"] for part in state["parts"]]
        sends = []
        for index, part in enumerate(state["parts"]):
            payload = {
                "task_id": state["task_id"],
                "prompt": state["prompt"],
                "part": part,
                "index": index,
                "titles": titles,
            }
            sends.append(Send("worker", payload))
        return sends

    def worker_node(self, payload):
        index = payload["index"]
        result = self.worker.answer(
            payload["prompt"],
            payload["part"],
            payload["titles"],
            task_id=payload["task_id"],
            key=index,
        )
        calls = [{"node": "worker", "index": index, **call} for call in result.pop("calls")]
        return {"results": [{"index": index, **result}], "calls": calls}

    def synthesizer_node(self, state):
        answer, parts_done, missing = synthesize(state["parts"], state["results"])
        if not missing:
            status = "complete"
        elif parts_done:
            status = "partial"
        else:
            status = "failed"
        return {
            "answer": answer,
            "parts_done": parts_done,
            "parts_missing": missing,
            "status": status,
            "fallback_used": False,
            "fallback_result": None,
        }

    def route(self, state):
        # only when most of the answer is gone, one missing section isn't worth a redo
        if self.use_fallback and state["parts_done"] * 2 < len(state["parts"]):
            return "fallback"
        return "judge"

    def fallback_node(self, state):
        part = {"title": "Answer", "instruction": state["prompt"]}
        result = self.worker.answer(
            state["prompt"], part, ["Answer"], task_id=state["task_id"], key="fallback"
        )
        calls = [{"node": "fallback", **call} for call in result.pop("calls")]
        update = {"fallback_used": True, "fallback_result": result, "calls": calls}
        if result["ok"]:
            update["answer"] = f"## Answer\n\n{result['text']}"
            update["status"] = "fallback"
        return update

    def judge_node(self, state):
        verdict, call = self.judge.score(state["prompt"], state["answer"])
        calls = [] if call is None else [{"node": "judge", **call}]
        return {"judge": verdict, "calls": calls}

    def run(self, task):
        start = time.perf_counter()
        state = self.graph.invoke(
            {"task_id": task["id"], "prompt": task["prompt"]},
            config={"max_concurrency": self.max_concurrency},
        )
        seconds = time.perf_counter() - start

        calls = state["calls"]
        attempted = list(state["results"])
        if state["fallback_result"]:
            attempted.append(state["fallback_result"])
        return {
            "task_id": task["id"],
            "category": task["category"],
            "prompt": task["prompt"],
            "plan_ok": state["plan_ok"],
            "plan_raw": state["plan_raw"],
            "parts": [part["title"] for part in state["parts"]],
            "parts_total": len(state["parts"]),
            "parts_done": state["parts_done"],
            "parts_missing": state["parts_missing"],
            "status": state["status"],
            "fallback_used": state["fallback_used"],
            "attempts_total": sum(result["attempts"] for result in attempted),
            "injected_total": sum(result["injected"] for result in attempted),
            "parts_recovered": sum(result["recovered"] for result in state["results"]),
            "results": sorted(state["results"], key=lambda r: r["index"]),
            "answer": state["answer"],
            "judge": state["judge"],
            "seconds": seconds,
            "llm_calls": len(calls),
            "input_tokens": sum(call["input_tokens"] for call in calls),
            "output_tokens": sum(call["output_tokens"] for call in calls),
            "thinking_tokens": sum(call["thinking_tokens"] for call in calls),
            "cost_usd": sum(call_cost(call) for call in calls),
            "judge_cost_usd": sum(call_cost(call) for call in calls if call["node"] == "judge"),
            "retries": sum(call.get("retries", 0) for call in calls),
            "calls": calls,
        }
