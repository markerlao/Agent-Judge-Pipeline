import operator
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from agentjudge.llm import call_cost

MIN_PARTS = 2
MAX_PARTS = 5
WORKER_WORD_LIMIT = 150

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
        data, call = self.llm.generate_json_call(prompt)
        parts = self.clean(data)
        if len(parts) < MIN_PARTS:
            # a bad plan still gets an answer, just from one worker doing the whole task
            return [{"title": "Answer", "instruction": task_prompt}], False, call
        return parts, True, call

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
    def __init__(self, llm):
        self.llm = llm

    def answer(self, task_prompt, part, all_titles):
        prompt = WORKER_PROMPT.format(
            task=task_prompt,
            titles=", ".join(all_titles),
            title=part["title"],
            instruction=part["instruction"],
            limit=WORKER_WORD_LIMIT,
        )
        result = {"title": part["title"], "text": "", "ok": False, "error": None, "call": None}
        try:
            text, result["call"] = self.llm.generate_call(prompt)
        except Exception as error:  # noqa: BLE001
            # one failed part shouldn't crash the whole run, day 4 adds retries and fallbacks
            result["error"] = f"{type(error).__name__}: {error}"
            return result
        if not text.strip():
            result["error"] = "empty answer"
            return result
        result["text"] = text.strip()
        result["ok"] = True
        return result


# no llm call here: cheap, deterministic, and the judge scores content not prose stitching
def synthesize(parts, results):
    sections = []
    # workers finish in any order, sort so sections match the plan
    for result in sorted(results, key=lambda r: r["index"]):
        if result["ok"]:
            title = parts[result["index"]]["title"]
            sections.append(f"## {title}\n\n{result['text']}")
    return "\n\n".join(sections), len(sections)


# the one place with types: langgraph needs the Annotated reducers to merge parallel results
class PipelineState(TypedDict):
    task_id: str
    prompt: str
    parts: list
    plan_ok: bool
    results: Annotated[list, operator.add]
    calls: Annotated[list, operator.add]
    answer: str
    parts_done: int


class AgentPipeline:
    def __init__(self, llm, max_concurrency=5):
        self.planner = Planner(llm)
        self.worker = Worker(llm)
        self.max_concurrency = max_concurrency
        self.graph = self.build_graph()

    def build_graph(self):
        builder = StateGraph(PipelineState)
        builder.add_node("planner", self.plan_node)
        builder.add_node("worker", self.worker_node)
        builder.add_node("synthesizer", self.synthesizer_node)
        builder.add_edge(START, "planner")
        builder.add_conditional_edges("planner", self.fan_out, ["worker"])
        builder.add_edge("worker", "synthesizer")
        builder.add_edge("synthesizer", END)
        return builder.compile()

    def plan_node(self, state):
        parts, plan_ok, call = self.planner.plan(state["prompt"])
        return {"parts": parts, "plan_ok": plan_ok, "calls": [{"node": "planner", **call}]}

    def fan_out(self, state):
        titles = [part["title"] for part in state["parts"]]
        sends = []
        for index, part in enumerate(state["parts"]):
            payload = {"prompt": state["prompt"], "part": part, "index": index, "titles": titles}
            sends.append(Send("worker", payload))
        return sends

    def worker_node(self, payload):
        result = self.worker.answer(payload["prompt"], payload["part"], payload["titles"])
        call = result.pop("call")
        index = payload["index"]
        calls = [] if call is None else [{"node": "worker", "index": index, **call}]
        return {"results": [{"index": index, **result}], "calls": calls}

    def synthesizer_node(self, state):
        answer, parts_done = synthesize(state["parts"], state["results"])
        return {"answer": answer, "parts_done": parts_done}

    def run(self, task):
        start = time.perf_counter()
        state = self.graph.invoke(
            {"task_id": task["id"], "prompt": task["prompt"]},
            config={"max_concurrency": self.max_concurrency},
        )
        seconds = time.perf_counter() - start

        calls = state["calls"]
        return {
            "task_id": task["id"],
            "category": task["category"],
            "prompt": task["prompt"],
            "plan_ok": state["plan_ok"],
            "parts": [part["title"] for part in state["parts"]],
            "parts_total": len(state["parts"]),
            "parts_done": state["parts_done"],
            "results": sorted(state["results"], key=lambda r: r["index"]),
            "answer": state["answer"],
            "seconds": seconds,
            "llm_calls": len(calls),
            "input_tokens": sum(call["input_tokens"] for call in calls),
            "output_tokens": sum(call["output_tokens"] for call in calls),
            "thinking_tokens": sum(call["thinking_tokens"] for call in calls),
            "cost_usd": sum(call_cost(call) for call in calls),
            "calls": calls,
        }
