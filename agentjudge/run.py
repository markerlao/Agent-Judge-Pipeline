import argparse
import json
import math
import statistics
from pathlib import Path

from agentjudge.faults import FaultInjector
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
    line = f"{start} parts={record['parts_done']}/{record['parts_total']}"
    if "status" in record:
        line += f" status={record['status']}"
    line += f" {record['seconds']:.2f}s ${record['cost_usd']:.6f}"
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


# records from before failure injection have no status
def record_status(record):
    if "status" in record:
        return record["status"]
    return "complete" if record["parts_done"] == record["parts_total"] else "partial"


def summarize(records, config=None):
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

    by_status = {}
    for record in done:
        by_status.setdefault(record_status(record), []).append(record)
    status_counts = {status: len(group) for status, group in by_status.items()}
    judge_by_status = {}
    for status, group in by_status.items():
        group_verdicts = judged_verdicts(group)
        judge_by_status[status] = {
            "judged": len(group_verdicts),
            "pass_rate": pass_rate(group_verdicts),
            "overall_mean": mean([verdict["overall"] for verdict in group_verdicts]),
        }

    complete = status_counts.get("complete", 0)
    completed = complete + status_counts.get("fallback", 0)
    completion_ci = wilson_interval(completed, len(done))
    if completion_ci:
        completion_ci = [round(bound, 3) for bound in completion_ci]

    return {
        "config": config,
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
        "status_counts": status_counts,
        "completion_rate": round(completed / len(done), 3) if done else None,
        "completion_ci": completion_ci,
        "all_parts_rate": round(complete / len(done), 3) if done else None,
        "fallback_used": sum(record.get("fallback_used", False) for record in done),
        "fallback_succeeded": status_counts.get("fallback", 0),
        "parts_recovered": sum(record.get("parts_recovered", 0) for record in done),
        "injected_total": sum(record.get("injected_total", 0) for record in done),
        # old runs made exactly one attempt per part
        "attempts_total": sum(
            record.get("attempts_total", len(record["results"])) for record in done
        ),
        "judge_by_status": judge_by_status,
    }


def default_paths(rate, recovery):
    if rate == 0 and recovery:
        return "results/pipeline_runs.jsonl", "results/pipeline_summary.json"
    # experiments go elsewhere so they never overwrite the normal run
    name = f"results/faults/rate{round(rate * 100):02d}_{'on' if recovery else 'off'}"
    return f"{name}_runs.jsonl", f"{name}_summary.json"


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
    parser.add_argument("--out")
    parser.add_argument("--summary")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-concurrency", type=int, default=5)
    parser.add_argument("--failure-rate", type=float, default=0, help="chance a worker call fails")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-recovery", action="store_true", help="no retries and no fallback")
    parser.add_argument("--worker-retries", type=int, default=2)
    args = parser.parse_args(argv)
    if not 0 <= args.failure_rate <= 1:
        parser.error("--failure-rate must be between 0 and 1")
    if args.worker_retries < 0:
        parser.error("--worker-retries can't be negative")

    recovery = not args.no_recovery
    worker_retries = args.worker_retries if recovery else 0
    out, summary_path = default_paths(args.failure_rate, recovery)
    faults = None
    if args.failure_rate > 0:
        faults = FaultInjector(args.failure_rate, args.seed)

    task_set = TaskSet.load()
    if args.tasks:
        tasks = [task_set.get(task_id.strip()) for task_id in args.tasks.split(",")]
    else:
        tasks = list(task_set)[: args.limit]

    llm = GeminiClient(model=args.model, client=client)
    pipeline = AgentPipeline(
        llm,
        max_concurrency=args.max_concurrency,
        faults=faults,
        worker_retries=worker_retries,
        use_fallback=recovery,
    )
    records = PipelineRunner(pipeline).run_all(tasks)
    config = {
        "failure_rate": args.failure_rate,
        "seed": args.seed,
        "recovery": recovery,
        "worker_retries": worker_retries,
    }
    summary = summarize(records, config)
    write_results(records, summary, args.out or out, args.summary or summary_path)
    print(json.dumps(summary, indent=2))
    # any errored task (bad key, daily quota) means half a result, fail the step so the workflow
    # doesn't commit it. the files are already written for reading the errors locally
    errored = summary["tasks_errored"]
    if errored:
        raise SystemExit(f"{errored} of {summary['tasks']} tasks errored, not a clean run")


if __name__ == "__main__":
    main()
