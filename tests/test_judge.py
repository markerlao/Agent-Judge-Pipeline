import json
from types import SimpleNamespace

import pytest
from test_graph import VERDICT, VERDICT_REPLY, BadRequest, make_llm

from agentjudge.judge import Judge, load_rubric
from agentjudge.llm import GeminiClient


@pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```"])
def test_good_verdict(wrap):
    llm = make_llm(judge=wrap.replace("{}", VERDICT_REPLY))
    verdict, call = Judge(llm).score("the task", "the answer")
    assert verdict == {"ok": True, "error": None, **VERDICT, "pass": True}
    assert call is llm.calls[0]
    prompt = llm.client.models.prompts[0]
    for wanted in (load_rubric(), "the task", "the answer", '"overall":'):
        assert wanted in prompt
    assert '{"parts":' not in prompt
    assert "Your section: " not in prompt


@pytest.mark.parametrize(
    "reply",
    [
        "{broken",
        "[1, 2]",
        json.dumps({**VERDICT, "pass": True, "overall": 6}),
        json.dumps({**VERDICT, "pass": True, "clarity": 0}),
        json.dumps({**VERDICT, "pass": True, "coverage": True}),
        json.dumps({**VERDICT, "pass": "true"}),
        json.dumps({**VERDICT, "pass": True, "reason": None}),
        json.dumps(VERDICT),
    ],
)
def test_bad_reply(reply):
    llm = make_llm(judge=reply)
    verdict, call = Judge(llm).score("t", "a")
    assert not verdict["ok"]
    assert verdict["error"] == "bad judge reply"
    assert verdict["raw"] == reply
    assert verdict["overall"] is None
    assert call is llm.calls[0]


class AlwaysFails:
    def generate_content(self, model, contents):
        raise BadRequest("boom")


def test_client_error():
    llm = GeminiClient(client=SimpleNamespace(models=AlwaysFails()))
    verdict, call = Judge(llm).score("t", "a")
    assert not verdict["ok"]
    assert verdict["error"] == "BadRequest: boom"
    assert verdict["pass"] is None
    assert call is None


def test_empty_answer_skips_the_call():
    llm = make_llm()
    verdict, call = Judge(llm).score("t", "  \n ")
    assert verdict["ok"]
    assert verdict["overall"] == 1
    assert verdict["pass"] is False
    assert call is None
    assert llm.client.models.prompts == []
