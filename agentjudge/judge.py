from pathlib import Path

from agentjudge.llm import parse_json

RUBRIC_PATH = Path(__file__).resolve().parent.parent / "eval" / "rubric.md"
SCORE_KEYS = ("coverage", "correctness", "clarity", "overall")
VERDICT_KEYS = ("reason", *SCORE_KEYS, "pass")

# reason comes first so it reasons before it scores
JUDGE_PROMPT = """Grade one answer to a task against the rubric below.
Judge only what is written, and don't reward length.

Rubric:
{rubric}

Task: {task}

Answer:
{answer}

Reply with JSON only, shaped exactly like this:
{{"reason": "one or two sentences", "coverage": 1-5, "correctness": 1-5, "clarity": 1-5, \
"overall": 1-5, "pass": true or false}}"""


def load_rubric(path=RUBRIC_PATH):
    return Path(path).read_text(encoding="utf-8")


# same keys every time so nothing downstream has to check which kind it got
def make_verdict(ok, error):
    verdict = {"ok": ok, "error": error}
    for key in VERDICT_KEYS:
        verdict[key] = None
    return verdict


class Judge:
    def __init__(self, llm, rubric=None):
        self.llm = llm
        self.rubric = load_rubric() if rubric is None else rubric

    def score(self, task_prompt, answer):
        if not answer.strip():
            # nothing to grade, don't pay for it
            verdict = make_verdict(True, None)
            verdict["reason"] = "empty answer"
            for key in SCORE_KEYS:
                verdict[key] = 1
            verdict["pass"] = False
            return verdict, None

        prompt = JUDGE_PROMPT.format(rubric=self.rubric, task=task_prompt, answer=answer)
        try:
            text, call = self.llm.generate_call(prompt)
        except Exception as error:  # noqa: BLE001
            # the answer is already paid for, a dead judge shouldn't throw it away
            return make_verdict(False, f"{type(error).__name__}: {error}"), None

        try:
            fields = self.clean(parse_json(text))
        except ValueError:
            fields = None
        if fields is None:
            verdict = make_verdict(False, "bad judge reply")
            verdict["raw"] = text[:1000]
            return verdict, call
        verdict = make_verdict(True, None)
        verdict.update(fields)
        return verdict, call

    def clean(self, data):
        if not isinstance(data, dict):
            return None
        for key in SCORE_KEYS:
            value = data.get(key)
            # type() not isinstance, True would pass as a 1
            if type(value) is not int or not 1 <= value <= 5:
                return None
        if not isinstance(data.get("pass"), bool) or not isinstance(data.get("reason"), str):
            return None
        fields = {}
        for key in VERDICT_KEYS:
            fields[key] = data[key]
        fields["reason"] = data["reason"].strip()[:500]
        return fields
