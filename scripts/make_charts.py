import argparse
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentjudge.report import STATUSES, load_runs, load_summaries
from agentjudge.run import record_status

# blue and orange stay apart for colour blind readers too
BLUE = "#2a78d6"
ORANGE = "#eb6834"


def clean_axes(ax):
    ax.spines[["top", "right"]].set_visible(False)
    ax.set_axisbelow(True)
    ax.grid(axis="y", alpha=0.3)


def save(fig, out_dir, name):
    path = Path(out_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    print(f"wrote {path}")


# returns the figure instead of saving so the app can draw the same chart
def completion_figure(summaries):
    usable = [s for s in summaries if s["summary"]["completion_rate"] is not None]
    if not usable:
        return None
    fig, ax = plt.subplots(figsize=(8, 4.5))
    # the labels go on opposite sides so the two lines don't write over each other
    lines = [(True, "recovery on", BLUE, 8), (False, "recovery off", ORANGE, -14)]
    for recovery, label, color, offset in lines:
        # sorted so the chart lines go left to right
        points = sorted(
            (s for s in usable if s["recovery"] == recovery), key=lambda s: s["failure_rate"]
        )
        if not points:
            continue
        x = [s["failure_rate"] * 100 for s in points]
        y = [s["summary"]["completion_rate"] for s in points]
        intervals = [s["summary"]["completion_ci"] for s in points]
        errors = [
            [max(0, rate - low) for rate, (low, _) in zip(y, intervals)],
            [max(0, high - rate) for rate, (_, high) in zip(y, intervals)],
        ]
        ax.errorbar(x, y, yerr=errors, marker="o", capsize=4, color=color, label=label)
        for xi, yi in zip(x, y):
            ax.annotate(f"{yi:.2f}", (xi, yi), (6, offset), textcoords="offset points")
    tasks = sorted({s["summary"]["tasks"] for s in usable})
    ax.set_xlabel(f"injected failure rate ({' / '.join(map(str, tasks))} tasks per config)")
    ax.set_ylabel("completion rate")
    ax.set_xticks([0, 20, 40], ["0%", "20%", "40%"])
    ax.set_xlim(-5, 47)
    ax.set_ylim(0, 1.08)
    ax.set_title("Task completion vs injected worker failure")
    ax.legend(loc="lower left", frameon=False)
    clean_axes(ax)
    fig.tight_layout()
    return fig


def judge_chart(records, out_dir):
    scores = {status: [] for status in STATUSES}
    for record in records:
        verdict = record.get("judge")
        if verdict and verdict["ok"]:
            scores[record_status(record)].append(verdict["overall"])
    if not any(scores.values()):
        print("no judged runs, skipping judge_by_status.png")
        return
    means = [sum(group) / len(group) if group else 0 for group in scores.values()]
    fig, ax = plt.subplots(figsize=(8, 4.5))
    bars = ax.bar(list(scores), means, color=BLUE, width=0.6)
    labels = []
    for group, value in zip(scores.values(), means):
        labels.append(f"{value:.2f} (n={len(group)})" if group else "n=0")
    ax.bar_label(bars, labels=labels, padding=3)
    ax.set_ylim(0, 5.5)
    ax.set_ylabel("mean judge overall score (1-5)")
    ax.set_title("Judge score by task status")
    clean_axes(ax)
    save(fig, out_dir, "judge_by_status.png")


def cost_latency_chart(summaries, out_dir):
    panels = [
        ("cost_per_task_usd", "Cost per task (USD)", "${:.5f}", BLUE),
        ("seconds_median", "Median seconds per task", "{:.1f}", ORANGE),
    ]
    usable = [s for s in summaries if s["summary"]["cost_per_task_usd"] is not None]
    if not usable:
        print("no cost or latency numbers, skipping cost_latency.png")
        return
    names = [s["name"] for s in usable]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5))
    for ax, (key, title, pattern, color) in zip(axes, panels):
        values = [s["summary"][key] for s in usable]
        bars = ax.bar(names, values, color=color, width=0.6)
        ax.bar_label(bars, labels=[pattern.format(v) for v in values], padding=3, fontsize=8)
        ax.set_title(title)
        ax.tick_params(axis="x", labelrotation=30)
        ax.margins(y=0.12)
        clean_axes(ax)
    save(fig, out_dir, "cost_latency.png")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--out-dir", help="default is docs/img under the root")
    args = parser.parse_args(argv)
    out_dir = args.out_dir or Path(args.root) / "docs" / "img"

    summaries = load_summaries(args.root)
    fig = completion_figure(summaries)
    if fig:
        save(fig, out_dir, "completion.png")
    else:
        print("no summaries, skipping completion.png")
    records = []
    for item in summaries:
        records += load_runs(item["name"], args.root)
    judge_chart(records, out_dir)
    cost_latency_chart(summaries, out_dir)


if __name__ == "__main__":
    main()
