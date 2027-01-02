import argparse
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentjudge.report import load_runs

CONFIG = "rate40_on"


def pick_task():
    records = load_runs(CONFIG, ROOT)
    if not records:
        raise SystemExit(f"no saved runs for {CONFIG}")
    # a run where a retry saved a part shows the most of what the pipeline does
    for record in records:
        if record.get("parts_recovered", 0) > 0 and record.get("status") == "complete":
            return record["task_id"]
    return records[0]["task_id"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8501")
    parser.add_argument("--task", default="auto")
    parser.add_argument("--out", default=str(ROOT / "docs" / "img" / "app.png"))
    args = parser.parse_args()
    task = pick_task() if args.task == "auto" else args.task

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1400, "height": 3000})
        page.goto(f"{args.url}/?config={CONFIG}&task={task}")
        # exact, otherwise the "Judge pass" table header matches before the run is drawn
        page.get_by_text("Judge", exact=True).first.wait_for(state="visible", timeout=120000)
        page.wait_for_timeout(3000)
        page.screenshot(path=args.out)
        browser.close()


if __name__ == "__main__":
    main()
