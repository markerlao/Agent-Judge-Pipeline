import re
from types import SimpleNamespace

import pytest

from agentjudge.llm import (
    DEFAULT_MODEL,
    GeminiClient,
    call_cost,
    is_daily_quota,
    main,
    parse_json,
)


class FakeModels:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def generate_content(self, model, contents):
        self.requests.append((model, contents))
        return self.response


class FakeClient:
    def __init__(self, text="hi", usage=None):
        self.models = FakeModels(SimpleNamespace(text=text, usage_metadata=usage))


def test_generate_returns_text_and_records_call():
    usage = SimpleNamespace(prompt_token_count=7, candidates_token_count=3, thoughts_token_count=5)
    llm = GeminiClient(client=FakeClient("answer", usage))

    assert llm.generate("question") == "answer"
    assert len(llm.calls) == 1
    assert llm.calls[0]["input_tokens"] == 7
    assert llm.calls[0]["output_tokens"] == 3
    assert llm.calls[0]["thinking_tokens"] == 5
    assert llm.calls[0]["seconds"] >= 0


@pytest.mark.parametrize("model", [DEFAULT_MODEL, "some-other-model"])
def test_model_name_passed_through(model):
    fake = FakeClient()
    GeminiClient(model=model, client=fake).generate("question")
    assert fake.models.requests == [(model, "question")]


def test_missing_usage_and_text():
    llm = GeminiClient(client=FakeClient(text=None, usage=None))
    assert llm.generate("question") == ""
    assert llm.calls[0]["input_tokens"] == 0
    assert llm.calls[0]["output_tokens"] == 0
    assert llm.calls[0]["thinking_tokens"] == 0


class FlakyModels:
    def __init__(self, failures):
        self.failures = failures
        self.attempts = 0

    def generate_content(self, model, contents):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise ConnectionError("429")
        return SimpleNamespace(text="ok", usage_metadata=None)


def test_retries_then_succeeds():
    waits = []
    client = SimpleNamespace(models=FlakyModels(2))
    llm = GeminiClient(client=client, retry_wait=20, sleep=waits.append)
    assert llm.generate("question") == "ok"
    assert waits == [20, 40]
    assert len(llm.calls) == 1
    assert llm.calls[0]["retries"] == 2


def test_gives_up_after_last_retry():
    waits = []
    models = FlakyModels(10)
    llm = GeminiClient(client=SimpleNamespace(models=models), retries=3, sleep=waits.append)
    with pytest.raises(ConnectionError):
        llm.generate("question")
    assert models.attempts == 4
    assert waits == [20, 40, 60]
    assert llm.calls == []


def test_call_cost():
    call = {"input_tokens": 1_000_000, "output_tokens": 400_000, "thinking_tokens": 600_000}
    assert call_cost(call) == pytest.approx(0.30 + 2.50)


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        GeminiClient()


class CodedError(Exception):
    def __init__(self, code):
        super().__init__(str(code))
        self.code = code


class AlwaysFails:
    def __init__(self, code):
        self.code = code
        self.tries = 0

    def generate_content(self, model, contents):
        self.tries += 1
        raise CodedError(self.code)


@pytest.mark.parametrize("code, tries", [(404, 1), (400, 1), (429, 4), (503, 4)])
def test_only_retries_errors_that_can_clear(code, tries):
    models = AlwaysFails(code)
    llm = GeminiClient(client=SimpleNamespace(models=models), retries=3, sleep=lambda s: None)
    with pytest.raises(CodedError):
        llm.generate("q")
    assert models.tries == tries


DAILY = "429 RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel-FreeTier"


@pytest.mark.parametrize(
    "message, daily",
    [(DAILY, True), ("429 GenerateRequestsPerMinutePerProjectPerModel-FreeTier", False)],
)
def test_is_daily_quota(message, daily):
    assert is_daily_quota(Exception(message)) is daily


class DailyQuota(Exception):
    code = 429


class OutOfQuota:
    def __init__(self):
        self.tries = 0

    def generate_content(self, model, contents):
        self.tries += 1
        raise DailyQuota(DAILY)


def test_daily_quota_is_not_retried():
    waits = []
    models = OutOfQuota()
    llm = GeminiClient(client=SimpleNamespace(models=models), sleep=waits.append)
    with pytest.raises(DailyQuota):
        llm.generate("q")
    assert models.tries == 1
    assert waits == []


@pytest.mark.parametrize(
    "text, expected",
    [
        ('  {"a": 1}\n', {"a": 1}),
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ('```\n{"a": 1}\n```', {"a": 1}),
        ('Here is the plan: {"a": [1, 2]} Hope that helps.', {"a": [1, 2]}),
        ('[{"a": 1}, {"a": 2}]', [{"a": 1}, {"a": 2}]),
        ("Steps: [1, 2] done", [1, 2]),
    ],
)
def test_parse_json(text, expected):
    assert parse_json(text) == expected


@pytest.mark.parametrize("text", ["no json here", "{broken", ""])
def test_parse_json_garbage(text):
    with pytest.raises(ValueError, match="could not parse JSON"):
        parse_json(text)


def test_parse_json_error_shows_first_200_chars():
    with pytest.raises(ValueError) as error:
        parse_json("x" * 200 + "y" * 50)
    assert "x" * 200 in str(error.value)
    assert "y" not in str(error.value).split(": ", 1)[1]


def test_generate_json():
    llm = GeminiClient(client=FakeClient('```json\n{"score": 4}\n```'))
    assert llm.generate_json("question") == {"score": 4}
    assert len(llm.calls) == 1


def test_total_cost():
    usage = SimpleNamespace(
        prompt_token_count=1_000_000, candidates_token_count=1_000_000, thoughts_token_count=0
    )
    llm = GeminiClient(client=FakeClient("hi", usage))
    assert llm.total_cost() == 0
    llm.generate("one")
    llm.generate("two")
    assert llm.total_cost() == pytest.approx(2 * (0.30 + 2.50))


def test_main_prints_text_and_stats(monkeypatch, capsys):
    usage = SimpleNamespace(prompt_token_count=12, candidates_token_count=5, thoughts_token_count=0)

    def fake_gemini(model):
        return GeminiClient(model=model, client=FakeClient("pipeline ok", usage))

    monkeypatch.setattr("agentjudge.llm.GeminiClient", fake_gemini)
    main(["say ok", "--model", "some-model"])

    text, stats = capsys.readouterr().out.splitlines()
    assert text == "pipeline ok"
    assert stats.startswith("model=some-model input_tokens=12 output_tokens=5 thinking_tokens=0 ")
    assert re.search(r" seconds=\d+\.\d\d cost_usd=0\.000016$", stats)


def test_generate_call_returns_its_own_stats():
    usage = SimpleNamespace(prompt_token_count=7, candidates_token_count=3, thoughts_token_count=0)
    llm = GeminiClient(client=FakeClient("answer", usage))
    text, call = llm.generate_call("question")
    assert text == "answer"
    assert call["input_tokens"] == 7
    assert call is llm.calls[0]


@pytest.mark.parametrize("text, parsed", [('{"a": 1}', {"a": 1}), ("{broken", None)])
def test_generate_json_call(text, parsed):
    llm = GeminiClient(client=FakeClient(text))
    result, call = llm.generate_json_call("question")
    assert result == parsed
    assert llm.calls == [call]
