import json

import pytest

from agentjudge.tasks import CATEGORIES, TaskSet


def make_line(task_id="t1", category="plan", prompt="do it"):
    return json.dumps({"id": task_id, "category": category, "prompt": prompt})


def write_tasks(tmp_path, lines):
    path = tmp_path / "tasks.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_real_file():
    tasks = TaskSet.load()
    assert len(tasks) == 40
    assert tasks.count_by_category() == {"explain": 10, "compare": 10, "plan": 10, "diagnose": 10}
    assert len({task["id"] for task in tasks}) == 40
    for task in tasks:
        assert task["prompt"].strip()


def test_get():
    tasks = TaskSet.load()
    assert tasks.get("t001")["category"] == "explain"
    with pytest.raises(KeyError):
        tasks.get("nope")


def test_count_includes_zeros_in_order():
    counts = TaskSet([{"id": "t1", "category": "plan", "prompt": "p"}]).count_by_category()
    assert list(counts) == list(CATEGORIES)
    assert counts == {"explain": 0, "compare": 0, "plan": 1, "diagnose": 0}


@pytest.mark.parametrize(
    "bad_line, message",
    [
        (make_line("t1"), "duplicate id"),
        (make_line("t2", category="poem"), "unknown category"),
        (json.dumps({"id": "t2", "category": "plan"}), "blank prompt"),
        (make_line("t2", prompt="   "), "blank prompt"),
        (make_line(""), "blank id"),
        (json.dumps({"id": "t2", "prompt": "p"}), "blank category"),
        ("{not json", "invalid JSON"),
        ("[1, 2]", "expected a JSON object"),
    ],
)
def test_bad_line_reports_its_number(tmp_path, bad_line, message):
    # the blank line is skipped but still has to count, so the bad one is line 3
    path = write_tasks(tmp_path, [make_line("t1"), "", bad_line])
    with pytest.raises(ValueError, match=f"line 3: .*{message}"):
        TaskSet.load(path)
