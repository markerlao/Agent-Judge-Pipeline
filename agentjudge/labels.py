import argparse
import csv
import json
import random
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHEET = ROOT / "eval" / "judge_labels_to_do.csv"
ANSWERS_MD = ROOT / "eval" / "judge_label_answers.md"
LABEL_SET = ROOT / "eval" / "judge_label_set.jsonl"
PER_CATEGORY = 8
SEED = 31
MIN_LABELS = 30

PASS_WORDS = {"yes": True, "y": True, "pass": True, "1": True}
PASS_WORDS.update({"no": False, "n": False, "fail": False, "0": False})

MD_HEADER = """# Answers to label

Read eval/rubric.md first. For each answer below fill in pass (yes/no) and score (1-5) in
judge_labels_to_do.csv. Don't open judge_label_set.jsonl or anything in results/ until you're
done, they have the judge's scores.
"""


class LabelSheet:
    def __init__(self, sheet=SHEET, answers_md=ANSWERS_MD, label_set=LABEL_SET):
        self.sheet = Path(sheet)
        self.answers_md = Path(answers_md)
        self.label_set = Path(label_set)

    def pick(self, records):
        grouped = {}
        for record in records:
            if "error" not in record and record["answer"].strip():
                grouped.setdefault(record["category"], []).append(record)
        rng = random.Random(SEED)
        picked = []
        for category in sorted(grouped):
            group = sorted(grouped[category], key=lambda r: r["task_id"])
            picked.extend(rng.sample(group, min(PER_CATEGORY, len(group))))
        return sorted(picked, key=lambda r: r["task_id"])

    def write(self, records):
        # never overwrite, the labels in there took an evening of reading
        if self.sheet.exists():
            print(f"{self.sheet} already exists, leaving it alone")
            return False
        picked = self.pick(records)
        # the first sheet gets frozen, so don't let a short test run or an unjudged file be it
        if len(picked) < MIN_LABELS:
            print(f"only {len(picked)} answers to pick from, need {MIN_LABELS}, no sheet written")
            return False
        for record in picked:
            if not record.get("judge"):
                print(f"{record['task_id']} has no judge verdict, no sheet written")
                return False
        self.sheet.parent.mkdir(parents=True, exist_ok=True)

        with open(self.sheet, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["task_id", "category", "pass", "score", "note"])
            for record in picked:
                writer.writerow([record["task_id"], record["category"], "", "", ""])

        # the judge's verdict stays out of this file so I'm not anchored
        blocks = [MD_HEADER]
        for record in picked:
            quoted = "\n".join(f"> {line}" for line in record["prompt"].splitlines())
            heading = f"## {record['task_id']} ({record['category']})"
            blocks.append(f"{heading}\n\n{quoted}\n\n{record['answer']}\n")
        self.answers_md.write_text("\n".join(blocks), encoding="utf-8")

        # frozen copy, a later run overwrites results/ and the labels would point at other answers
        with open(self.label_set, "w", encoding="utf-8") as f:
            for record in picked:
                row = {}
                for key in ("task_id", "category", "prompt", "answer", "judge"):
                    row[key] = record.get(key)
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True

    def read_labels(self):
        labels = {}
        # utf-8-sig because excel likes to add a BOM
        with open(self.sheet, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                passed = (row.get("pass") or "").strip().lower()
                score = (row.get("score") or "").strip()
                if not passed and not score:
                    continue
                where = f"line {reader.line_num} ({row['task_id']})"
                if passed not in PASS_WORDS:
                    raise ValueError(f"{where}: pass should be yes or no, got {passed!r}")
                if score not in ("1", "2", "3", "4", "5"):
                    raise ValueError(f"{where}: score should be 1 to 5, got {score!r}")
                labels[row["task_id"]] = {"pass": PASS_WORDS[passed], "score": int(score)}
        return labels

    def read_set(self):
        rows = {}
        with open(self.label_set, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    rows[row["task_id"]] = row
        return rows


# agreement beyond what two raters with these pass rates would get by luck
def cohen_kappa(pairs):
    if not pairs:
        return None
    n = len(pairs)
    observed = sum(human == judge for human, judge in pairs) / n
    human_rate = sum(human for human, _ in pairs) / n
    judge_rate = sum(judge for _, judge in pairs) / n
    chance = human_rate * judge_rate + (1 - human_rate) * (1 - judge_rate)
    if chance == 1:
        # both always said the same thing, nothing to measure
        return None
    return (observed - chance) / (1 - chance)


def bootstrap_ci(values, resamples=2000, seed=0):
    if not values:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(resamples):
        means.append(statistics.mean(rng.choices(values, k=len(values))))
    means.sort()
    low = means[int(0.025 * resamples)]
    high = means[int(0.975 * resamples) - 1]
    return [round(low, 3), round(high, 3)]


def agreement(labels, label_set):
    pairs = []
    skipped = 0
    for task_id, human in labels.items():
        if task_id not in label_set:
            continue
        verdict = label_set[task_id]["judge"]
        if not verdict or not verdict["ok"]:
            skipped += 1
            continue
        pairs.append((human, verdict))

    result = {"labelled": len(labels), "compared": len(pairs), "skipped_judge_failed": skipped}
    keys = (
        "pass_agreement",
        "pass_agreement_ci",
        "kappa",
        "human_pass_rate",
        "judge_pass_rate",
        "confusion",
        "score_exact",
        "score_within_1",
        "score_mae",
        "mean_score_human",
        "mean_score_judge",
    )
    for key in keys:
        result[key] = None
    if not pairs:
        return result

    n = len(pairs)
    passes = [(human["pass"], judge["pass"]) for human, judge in pairs]
    same = [float(human == judge) for human, judge in passes]
    gaps = [abs(human["score"] - judge["overall"]) for human, judge in pairs]
    kappa = cohen_kappa(passes)

    result["pass_agreement"] = round(sum(same) / n, 3)
    result["pass_agreement_ci"] = bootstrap_ci(same)
    result["kappa"] = None if kappa is None else round(kappa, 3)
    result["human_pass_rate"] = round(sum(human for human, _ in passes) / n, 3)
    result["judge_pass_rate"] = round(sum(judge for _, judge in passes) / n, 3)
    result["confusion"] = {
        "both_pass": passes.count((True, True)),
        "both_fail": passes.count((False, False)),
        "human_pass_judge_fail": passes.count((True, False)),
        "human_fail_judge_pass": passes.count((False, True)),
    }
    result["score_exact"] = round(sum(gap == 0 for gap in gaps) / n, 3)
    result["score_within_1"] = round(sum(gap <= 1 for gap in gaps) / n, 3)
    result["score_mae"] = round(sum(gaps) / n, 3)
    result["mean_score_human"] = round(statistics.mean(human["score"] for human, _ in pairs), 2)
    result["mean_score_judge"] = round(statistics.mean(judge["overall"] for _, judge in pairs), 2)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m agentjudge.labels")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("make")
    make.add_argument("--runs", default="results/pipeline_runs.jsonl")
    agree = commands.add_parser("agree")
    agree.add_argument("--out", default="results/judge_agreement.json")
    args = parser.parse_args(argv)

    sheet = LabelSheet()
    if args.command == "make":
        with open(args.runs, encoding="utf-8") as f:
            records = [json.loads(line) for line in f if line.strip()]
        if sheet.write(records):
            print(f"wrote {len(sheet.pick(records))} answers to label in {sheet.sheet}")
        return

    labels = sheet.read_labels()
    if not labels:
        print("no labels yet")
        return
    text = json.dumps(agreement(labels, sheet.read_set()), indent=2)
    print(text)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
