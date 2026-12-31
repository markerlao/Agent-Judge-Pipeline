import json

import pytest

from agentjudge import labels
from agentjudge.labels import LabelSheet, agreement, bootstrap_ci, cohen_kappa


def make_record(number, category, answer="an answer", overall=4, passed=True, ok=True):
    return {
        "task_id": f"t{number:03d}",
        "category": category,
        "prompt": f"task {number}",
        "answer": answer,
        "judge": {"ok": ok, "overall": overall, "pass": passed, "reason": "SECRET REASON"},
    }


def make_sheet(tmp_path):
    return LabelSheet(tmp_path / "sheet.csv", tmp_path / "answers.md", tmp_path / "set.jsonl")


def test_pick_is_deterministic_and_capped(tmp_path):
    records = [make_record(n, "plan") for n in range(20)]
    records += [make_record(n, "explain") for n in range(20, 23)]
    records += [make_record(30, "explain", answer="  "), {"task_id": "t031", "error": "X"}]
    sheet = make_sheet(tmp_path)
    picked = [record["task_id"] for record in sheet.pick(records)]
    assert picked == [record["task_id"] for record in sheet.pick(records[::-1])]
    assert picked == sorted(picked)
    assert len(picked) == 8 + 3
    assert "t030" not in picked


def test_write_hides_the_judge_and_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setattr(labels, "MIN_LABELS", 1)
    sheet = make_sheet(tmp_path)
    assert sheet.write([make_record(1, "plan")])
    rows = sheet.sheet.read_text(encoding="utf-8").splitlines()
    assert rows == ["task_id,category,pass,score,note", "t001,plan,,,"]
    text = sheet.answers_md.read_text(encoding="utf-8")
    assert "## t001 (plan)\n\n> task 1\n\nan answer" in text
    assert "SECRET" not in text
    assert "overall" not in text
    assert sheet.read_set()["t001"]["judge"]["overall"] == 4

    before = [p.read_bytes() for p in (sheet.sheet, sheet.answers_md, sheet.label_set)]
    assert not sheet.write([make_record(2, "plan")])
    assert [p.read_bytes() for p in (sheet.sheet, sheet.answers_md, sheet.label_set)] == before


def test_write_refuses_short_or_unjudged_runs(tmp_path):
    sheet = make_sheet(tmp_path)
    categories = ["explain", "compare", "plan", "diagnose"]
    records = [make_record(n, categories[n % 4]) for n in range(40)]
    assert not sheet.write(records[:20])
    old_style = [dict(record, judge=None) for record in records]
    assert not sheet.write(old_style)
    assert not sheet.sheet.exists()
    assert sheet.write(records)
    assert len(sheet.read_set()) == 32


def write_csv(sheet, *rows):
    text = "\n".join(["task_id,category,pass,score,note", *rows]) + "\n"
    sheet.sheet.write_text(text, encoding="utf-8")


def test_read_labels(tmp_path):
    sheet = make_sheet(tmp_path)
    write_csv(sheet, "t001,plan, YES ,4,ok", "t002,plan,,,", "t003,plan,fail,1,", "t004,plan,0,2,")
    assert sheet.read_labels() == {
        "t001": {"pass": True, "score": 4},
        "t003": {"pass": False, "score": 1},
        "t004": {"pass": False, "score": 2},
    }


@pytest.mark.parametrize(
    "row", ["t002,plan,yes,,", "t002,plan,,3,", "t002,plan,maybe,3,", "t002,plan,no,6,"]
)
def test_read_labels_bad_row(tmp_path, row):
    sheet = make_sheet(tmp_path)
    write_csv(sheet, "t001,plan,yes,4,", row)
    with pytest.raises(ValueError, match=r"line 3 \(t002\)"):
        sheet.read_labels()


def test_cohen_kappa():
    assert cohen_kappa([(True, True), (False, False)]) == 1.0
    assert cohen_kappa([(True, True), (True, True)]) is None
    # observed 0.6, both pass 60% so chance is 0.6*0.6 + 0.4*0.4 = 0.52
    pairs = [(True, True)] * 2 + [(False, False)] + [(True, False), (False, True)]
    assert cohen_kappa(pairs) == pytest.approx(0.08 / 0.48)


def test_bootstrap_ci():
    assert bootstrap_ci([1.0] * 10) == [1.0, 1.0]
    assert bootstrap_ci([]) is None


def test_agreement():
    records = [
        make_record(1, "plan", overall=5, passed=True),
        make_record(2, "plan", overall=4, passed=True),
        make_record(3, "plan", overall=2, passed=False),
        make_record(4, "plan", overall=4, passed=True),
        make_record(5, "plan", ok=False),
    ]
    label_set = {record["task_id"]: record for record in records}
    human = {
        "t001": {"pass": True, "score": 5},
        "t002": {"pass": False, "score": 2},
        "t003": {"pass": False, "score": 2},
        "t004": {"pass": True, "score": 5},
        "t005": {"pass": True, "score": 4},
        "t999": {"pass": True, "score": 4},
    }
    result = agreement(human, label_set)
    assert result["labelled"] == 6
    assert result["compared"] == 4
    assert result["skipped_judge_failed"] == 1
    assert result["pass_agreement"] == 0.75
    low, high = result["pass_agreement_ci"]
    assert low <= 0.75 <= high
    # chance is 0.5*0.75 + 0.5*0.25 = 0.5
    assert result["kappa"] == 0.5
    assert result["human_pass_rate"] == 0.5
    assert result["judge_pass_rate"] == 0.75
    assert result["confusion"] == {
        "both_pass": 2,
        "both_fail": 1,
        "human_pass_judge_fail": 0,
        "human_fail_judge_pass": 1,
    }
    assert result["score_exact"] == 0.5
    assert result["score_within_1"] == 0.75
    assert result["score_mae"] == 0.75
    assert result["mean_score_human"] == 3.5
    assert result["mean_score_judge"] == 3.75


def test_agreement_nothing_to_compare():
    result = agreement({"t001": {"pass": True, "score": 4}}, {})
    assert result["compared"] == 0
    assert result["kappa"] is None
    assert result["pass_agreement"] is None


def test_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(labels, "MIN_LABELS", 1)
    sheet = make_sheet(tmp_path)
    monkeypatch.setattr(labels, "LabelSheet", lambda: sheet)
    runs = tmp_path / "runs.jsonl"
    runs.write_text(json.dumps(make_record(1, "plan")) + "\n", encoding="utf-8")
    out = tmp_path / "new" / "agreement.json"

    labels.main(["make", "--runs", str(runs)])
    assert "wrote 1 answers" in capsys.readouterr().out
    labels.main(["agree", "--out", str(out)])
    assert capsys.readouterr().out == "no labels yet\n"
    assert not out.exists()

    write_csv(sheet, "t001,plan,yes,4,")
    labels.main(["agree", "--out", str(out)])
    assert json.loads(out.read_text(encoding="utf-8"))["pass_agreement"] == 1.0
