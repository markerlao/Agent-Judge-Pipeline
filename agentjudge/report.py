import argparse
import json
from pathlib import Path

from agentjudge.run import default_paths

# failure rate, recovery on
CONFIGS = [(0, True), (0, False), (0.2, True), (0.2, False), (0.4, True), (0.4, False)]
STATUSES = ("complete", "fallback", "partial", "failed")


def config_name(rate, recovery):
    return f"rate{round(rate * 100):02d}_{'on' if recovery else 'off'}"


def load_summaries(root="."):
    summaries = []
    for rate, recovery in CONFIGS:
        path = Path(root) / default_paths(rate, recovery)[1]
        if not path.exists():
            continue
        summary = json.loads(path.read_text(encoding="utf-8"))
        # a file left over from before recovery existed must not pass as a fresh run
        config = summary.get("config") or {}
        if config.get("failure_rate") != rate or config.get("recovery") != recovery:
            continue
        summaries.append(
            {
                "name": config_name(rate, recovery),
                "failure_rate": rate,
                "recovery": recovery,
                "summary": summary,
            }
        )
    return summaries


def load_runs(name, root="."):
    for rate, recovery in CONFIGS:
        if config_name(rate, recovery) != name:
            continue
        path = Path(root) / default_paths(rate, recovery)[0]
        if path.exists():
            with open(path, encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
    return []


def table_rows(summaries):
    rows = []
    for item in summaries:
        summary = item["summary"]
        counts = {status: summary["status_counts"].get(status, 0) for status in STATUSES}
        rows.append(
            {
                "failure_rate": f"{round(item['failure_rate'] * 100)}%",
                "recovery": "on" if item["recovery"] else "off",
                "tasks": summary["tasks"],
                "tasks_errored": summary["tasks_errored"],
                "completion_rate": summary["completion_rate"],
                "completion_ci": summary["completion_ci"],
                "status_counts": counts,
                "judge_pass_rate": summary["judge_pass_rate"],
                "cost_per_task_usd": summary["cost_per_task_usd"],
                "seconds_median": summary["seconds_median"],
                "seconds_p95": summary["seconds_p95"],
                "injected_total": summary["injected_total"],
                "parts_recovered": summary["parts_recovered"],
            }
        )
    return rows


def show(value, pattern="{:.2f}"):
    return "n/a" if value is None else pattern.format(value)


def markdown_table(rows):
    header = [
        "Injected failure",
        "Recovery",
        "Completed",
        "95% CI",
        "Complete / fallback / partial / failed",
        "Judge pass",
        "Cost per task",
        "Median s",
        "p95 s",
    ]
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    for row in rows:
        counts = row["status_counts"]
        completed = "n/a"
        if row["completion_rate"] is not None:
            # errored tasks are left out of the rate, so leave them out of the fraction too
            done = row["tasks"] - row["tasks_errored"]
            finished = counts["complete"] + counts["fallback"]
            completed = f"{finished}/{done} ({row['completion_rate']:.2f})"
        interval = row["completion_ci"]
        cells = [
            row["failure_rate"],
            row["recovery"],
            completed,
            "n/a" if interval is None else f"{interval[0]:.2f}-{interval[1]:.2f}",
            " / ".join(str(counts[status]) for status in STATUSES),
            show(row["judge_pass_rate"]),
            show(row["cost_per_task_usd"], "${:.5f}"),
            show(row["seconds_median"]),
            show(row["seconds_p95"]),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m agentjudge.report")
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)

    summaries = load_summaries(args.root)
    if not summaries:
        raise SystemExit(f"no experiment summaries found under {args.root}/results")
    table = markdown_table(table_rows(summaries))
    print(table)
    out = Path(args.root) / "results" / "failure_table.md"
    out.write_text(table + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
