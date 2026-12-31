import argparse
import json
import math
import statistics
from pathlib import Path

from agentjudge.graph import AgentPipeline
from agentjudge.llm import DEFAULT_MODEL, GeminiClient
from agentjudge.tasks import TaskSet


class PipelineRunner:
    def __init__(self, pipeline):
        self.pipeline = pipeline

    def run_all(self, tasks):
        records = []
        for task in tasks:
            try:
                record = self.pipeline.run(task)
            except Exception as error:  # noqa: BLE001
                # one bad call shouldn't throw away a 40-task run
                record = {
                    "task_id": task["id"],
                    "category": task["category"],
                    "error": f"{type(error).__name__}: {error}",
                }
            print(format_record(record))
            records.append(record)
        return records


def format_record(record):
    start = f"{record['task_id']} {record['category']}"
    if "error" in record:
        return f"{start} error {record['error']}"
    line = (
        f"{start} parts={record['parts_done']}/{record['parts_total']} "
        f"{record['seconds']:.2f}s ${record['cost_usd']:.6f}"
    )
    verdict = record.get("judge")
    if verdict is None:
        return line
    if not verdict["ok"]:
        return f"{line} judge=error"
    return f"{line} judge={verdict['overall']}/5 {'pass' if verdict['pass'] else 'fail'}"


# these give None when every task errored, a 0 would look like a real measurement
def mean(values, digits=2):
    return round(statistics.mean(values), digits) if values else None


def median(values):
    return round(statistics.median(values), 2) if values else None


def p95(values):
    if not values:
        return None
    if len(values) < 2:
        return round(values[0], 2)
    return round(statistics.quantiles(values, n=20, method="inclusive")[18], 2)


# wilson instead of the normal approximation, it behaves near 0% and 100% with few tasks
def wilson_interval(successes, n, z=1.96):
    if n == 0:
        return None
    rate = successes / n
    bottom = 1 + z**2 / n
    middle = (rate + z**2 / (2 * n)) / bottom
    half = z * math.sqrt(rate * (1 - rate) / n + z**2 / (4 * n**2)) / bottom
    return [max(0.0, middle - half), min(1.0, middle + half)]


# old records have no judge key, they count as not judged
def judged_verdicts(records):
    verdicts = []
    for record in records:
        verdict = record.get("judge")
        if verdict and verdict["ok"]:
            verdicts.append(verdict)
    return verdicts


def pass_rate(verdicts):
    if not verdicts:
        return None
    return round(sum(verdict["pass"] for verdict in verdicts) / len(verdicts), 3)


def summarize(records):
    done = [record for record in records if "error" not in record]
    parts = [record["parts_total"] for record in done]
    seconds = [record["seconds"] for record in done]
    costs = [record["cost_usd"] for record in done]

    hist = {}
    for count in sorted(parts):
        hist[str(count)] = hist.get(str(count), 0) + 1

    grouped = {}
    for record in done:
        grouped.setdefault(record["category"], []).append(record)
    by_category = {}
    for category, group in grouped.items():
        by_category[category] = {
            "tasks": len(group),
            "parts_mean": mean([record["parts_total"] for record in group]),
            "seconds_median": median([record["seconds"] for record in group]),
            "judge_pass_rate": pass_rate(judged_verdicts(group)),
        }

    worker_calls = 0
    worker_failures = 0
    for record in done:
        # counted from results, a call that raised leaves nothing in calls
        worker_calls += len(record["results"])
        worker_failures += sum(not result["ok"] for result in record["results"])

    verdicts = judged_verdicts(done)
    judge_failures = 0
    judge_costs = []
    calls_with_retries = 0
    retries_total = 0
    for record in done:
        if record.get("judge") and not record["judge"]["ok"]:
            judge_failures += 1
        if "judge_cost_usd" in record:
            judge_costs.append(record["judge_cost_usd"])
        for call in record.get("calls", []):
            retries = call.get("retries", 0)
            retries_total += retries
            calls_with_retries += retries > 0

    passed = sum(verdict["pass"] for verdict in verdicts)
    interval = wilson_interval(passed, len(verdicts))
    if interval:
        interval = [round(bound, 3) for bound in interval]
    overall = [verdict["overall"] for verdict in verdicts]
    overall_hist = {}
    for score in sorted(overall):
        overall_hist[str(score)] = overall_hist.get(str(score), 0) + 1

    return {
        "tasks": len(records),
        "tasks_errored": len(records) - len(done),
        "plan_fallbacks": sum(not record["plan_ok"] for record in done),
        "parts_mean": mean(parts),
        "parts_min": min(parts, default=None),
        "parts_max": max(parts, default=None),
        "parts_hist": hist,
        "worker_calls": worker_calls,
        "worker_failures": worker_failures,
        "all_parts_done": sum(record["parts_done"] == record["parts_total"] for record in done),
        "seconds_median": median(seconds),
        "seconds_p95": p95(seconds),
        "cost_total_usd": round(sum(costs), 6),
        "cost_per_task_usd": mean(costs, 6),
        "tokens_in_mean": mean([record["input_tokens"] for record in done]),
        "tokens_out_mean": mean([record["output_tokens"] for record in done]),
        "judged": len(verdicts),
        "judge_failures": judge_failures,
        "judge_pass": passed,
        "judge_pass_rate": pass_rate(verdicts),
        "judge_pass_ci": interval,
        "judge_overall_mean": mean(overall),
        "judge_overall_hist": overall_hist,
        "judge_cost_per_task_usd": mean(judge_costs, 6),
        "calls_with_retries": calls_with_retries,
        "retries_total": retries_total,
        "by_category": by_category,
    }


def write_results(records, summary, out, summary_path):
    out = Path(out)
    summary_path = Path(summary_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def main(argv=None, client=None):
    parser = argparse.ArgumentParser(prog="python -m agentjudge.run")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--tasks", help="comma separated task ids")
    which.add_argument("--limit", type=int, help="first N tasks, default all")
    parser.add_argument("--out", default="results/pipeline_runs.jsonl")
    parser.add_argument("--summary", default="results/pipeline_summary.json")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-concurrency", type=int, default=5)
    args = parser.parse_args(argv)

    task_set = TaskSet.load()
    if args.tasks:
        tasks = [task_set.get(task_id.strip()) for task_id in args.tasks.split(",")]
    else:
        tasks = list(task_set)[: args.limit]

    llm = GeminiClient(model=args.model, client=client)
    runner = PipelineRunner(AgentPipeline(llm, max_concurrency=args.max_concurrency))
    records = runner.run_all(tasks)
    summary = summarize(records)
    write_results(records, summary, args.out, args.summary)
    print(json.dumps(summary, indent=2))
    # a bad key errors every task, fail the step so the workflow doesn't commit a file of errors
    if records and summary["tasks_errored"] == summary["tasks"]:
        raise SystemExit("every task errored")


if __name__ == "__main__":
    main()
