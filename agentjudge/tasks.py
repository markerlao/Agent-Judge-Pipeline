import json
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "tasks.jsonl"
CATEGORIES = ("explain", "compare", "plan", "diagnose")


class TaskSet:
    def __init__(self, tasks):
        self.tasks = tasks

    @classmethod
    def load(cls, path=DEFAULT_PATH):
        tasks = []
        seen = set()
        with open(path, encoding="utf-8") as f:
            for number, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                try:
                    task = json.loads(line)
                except ValueError as error:
                    raise ValueError(f"line {number}: invalid JSON ({error})") from error
                if not isinstance(task, dict):
                    # load only ever raises ValueError, so callers have one thing to catch
                    raise ValueError(f"line {number}: expected a JSON object")  # noqa: TRY004
                for key in ("id", "category", "prompt"):
                    value = task.get(key)
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError(f"line {number}: missing or blank {key}")
                if task["category"] not in CATEGORIES:
                    raise ValueError(f"line {number}: unknown category {task['category']}")
                if task["id"] in seen:
                    raise ValueError(f"line {number}: duplicate id {task['id']}")
                seen.add(task["id"])
                tasks.append(task)
        return cls(tasks)

    def __len__(self):
        return len(self.tasks)

    def __iter__(self):
        return iter(self.tasks)

    def get(self, task_id):
        for task in self.tasks:
            if task["id"] == task_id:
                return task
        raise KeyError(task_id)

    def count_by_category(self):
        counts = {}
        for category in CATEGORIES:
            counts[category] = 0
        for task in self.tasks:
            counts[task["category"]] += 1
        return counts


def main():
    tasks = TaskSet.load()
    print(f"total: {len(tasks)}")
    for category, count in tasks.count_by_category().items():
        print(f"{category}: {count}")


if __name__ == "__main__":
    main()
