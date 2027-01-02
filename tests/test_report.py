import importlib.util
import json
from pathlib import Path

import pytest

from agentjudge import report

ROOT = Path(__file__).resolve().parent.parent


def make_summary(rate, recovery, **changes):
    summary = {
        "config": {"failure_rate": rate, "recovery": recovery},
        "tasks": 40,
        "tasks_errored": 0,
        "status_counts": {"complete": 29, "fallback": 1, "partial": 10},
        "completion_rate": 0.75,
        "completion_ci": [0.598, 0.858],
        "judge_pass_rate": 1.0,
        "cost_per_task_usd": 0.002013,
        "seconds_median": 7.0,
        "seconds_p95": 63.65,
        "injected_total": 64,
        "parts_recovered": 28,
    }
    summary.update(changes)
    return summary


def write_summary(root, path, summary):
    path = root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary), encoding="utf-8")


def write_configs(root):
    write_summary(root, "results/faults/rate40_off_summary.json", make_summary(0.4, False))
    write_summary(root, "results/faults/rate40_on_summary.json", make_summary(0.4, True))
    write_summary(root, "results/faults/rate20_on_summary.json", make_summary(0.2, True))


def test_config_name():
    assert report.config_name(0, True) == "rate00_on"
    assert report.config_name(0.4, False) == "rate40_off"


def test_load_summaries_in_order_and_skips_stale(tmp_path):
    write_configs(tmp_path)
    old = make_summary(0, True, config={"failure_rate": 0})
    write_summary(tmp_path, "results/pipeline_summary.json", old)
    # a file whose config says something else than its name
    write_summary(tmp_path, "results/faults/rate20_off_summary.json", make_summary(0.4, False))
    names = [item["name"] for item in report.load_summaries(tmp_path)]
    assert names == ["rate20_on", "rate40_on", "rate40_off"]

    write_summary(tmp_path, "results/pipeline_summary.json", make_summary(0, True, config=None))
    assert len(report.load_summaries(tmp_path)) == 3
    write_summary(tmp_path, "results/pipeline_summary.json", make_summary(0, True))
    assert report.load_summaries(tmp_path)[0]["name"] == "rate00_on"


def test_load_runs(tmp_path):
    assert report.load_runs("rate40_on", tmp_path) == []
    path = tmp_path / "results/faults/rate40_on_runs.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"task_id": "t001"}\n{"task_id": "t002"}\n', encoding="utf-8")
    assert [r["task_id"] for r in report.load_runs("rate40_on", tmp_path)] == ["t001", "t002"]


def test_table_rows_and_markdown(tmp_path):
    write_configs(tmp_path)
    rows = report.table_rows(report.load_summaries(tmp_path))
    assert rows[0]["failure_rate"] == "20%"
    assert rows[2]["recovery"] == "off"
    assert rows[0]["status_counts"] == {"complete": 29, "fallback": 1, "partial": 10, "failed": 0}
    line = report.markdown_table(rows).splitlines()[2]
    assert line == (
        "| 20% | on | 30/40 (0.75) | 0.60-0.86 | 29 / 1 / 10 / 0 | 1.00 | $0.00201 "
        "| 7.00 | 63.65 |"
    )


def test_markdown_table_none_values():
    summary = make_summary(
        0.4,
        True,
        tasks_errored=40,
        status_counts={},
        completion_rate=None,
        completion_ci=None,
        judge_pass_rate=None,
        cost_per_task_usd=None,
        seconds_median=None,
        seconds_p95=None,
    )
    rows = report.table_rows([{"failure_rate": 0.4, "recovery": True, "summary": summary}])
    assert rows[0]["completion_rate"] is None
    line = report.markdown_table(rows).splitlines()[2]
    assert line == "| 40% | on | n/a | n/a | 0 / 0 / 0 / 0 | n/a | n/a | n/a | n/a |"


def test_main_writes_table(tmp_path, capsys):
    with pytest.raises(SystemExit, match="no experiment summaries"):
        report.main(["--root", str(tmp_path)])
    write_configs(tmp_path)
    report.main(["--root", str(tmp_path)])
    table = (tmp_path / "results/failure_table.md").read_text(encoding="utf-8")
    assert table == capsys.readouterr().out
    assert table.count("\n") == 5


def test_make_charts(tmp_path):
    spec = importlib.util.spec_from_file_location("make_charts", ROOT / "scripts/make_charts.py")
    make_charts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(make_charts)

    write_configs(tmp_path)
    records = [
        {"status": "complete", "judge": {"ok": True, "overall": 5}},
        {"status": "partial", "judge": {"ok": True, "overall": 3}},
        {"status": "failed", "judge": {"ok": False, "overall": None}},
        {"task_id": "t004", "error": "X: y"},
    ]
    lines = "".join(json.dumps(record) + "\n" for record in records)
    (tmp_path / "results/faults/rate40_on_runs.jsonl").write_text(lines, encoding="utf-8")

    out = tmp_path / "img"
    make_charts.main(["--root", str(tmp_path), "--out-dir", str(out)])
    for name in ("completion.png", "judge_by_status.png", "cost_latency.png"):
        assert (out / name).exists()
