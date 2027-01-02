import argparse
import json
import os
import time

# 2.5 flash got switched off for new keys (404 on 26 Dec), the error pointed here
DEFAULT_MODEL = "gemini-3.5-flash-lite"

# USD per 1M tokens, gemini-3.5-flash-lite paid tier list price checked 26 Dec 2026,
# thinking tokens counted as output
PRICE_PER_M_INPUT = 0.30
PRICE_PER_M_OUTPUT = 2.50


def call_cost(call):
    output = call["output_tokens"] + call["thinking_tokens"]
    return (call["input_tokens"] * PRICE_PER_M_INPUT + output * PRICE_PER_M_OUTPUT) / 1e6


def is_daily_quota(error):
    return "PerDay" in str(error)


def parse_json(text):
    cleaned = text.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned[3:-3].removeprefix("json").strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass

    # replies often have a sentence before or after the json, cut down to the brackets
    starts = [i for i in (cleaned.find("{"), cleaned.find("[")) if i != -1]
    if starts:
        start = min(starts)
        closer = "}" if cleaned[start] == "{" else "]"
        end = cleaned.rfind(closer)
        try:
            return json.loads(cleaned[start : end + 1])
        except ValueError:
            pass
    raise ValueError("could not parse JSON from: " + text[:200])


class GeminiClient:
    def __init__(
        self, model=DEFAULT_MODEL, client=None, retries=3, retry_wait=20, sleep=time.sleep
    ):
        if client is None:
            key = os.environ.get("GEMINI_API_KEY")
            if not key:
                raise RuntimeError("GEMINI_API_KEY is not set, export it before using GeminiClient")
            # imported late so tests don't need the sdk or a key
            from google import genai

            client = genai.Client(api_key=key)
        self.client = client
        self.model = model
        self.retries = retries
        self.retry_wait = retry_wait
        self.sleep = sleep
        # one entry per call, needed later to report latency and cost per query
        self.calls = []

    def generate(self, prompt):
        text, _ = self.generate_call(prompt)
        return text

    def generate_call(self, prompt):
        # hands the stats back with the text because workers share one client across threads,
        # so calls[-1] could be someone else's call
        attempt = 0
        while True:
            start = time.perf_counter()
            try:
                response = self.client.models.generate_content(model=self.model, contents=prompt)
                break
            except Exception as error:
                attempt += 1
                # a 404 or a bad key won't fix itself, only rate limits and server errors are worth a wait
                code = getattr(error, "code", None)
                if attempt > self.retries or (code and 400 <= code < 500 and code != 429):
                    raise
                # a daily quota won't come back for hours, waiting just burns the run
                if code == 429 and is_daily_quota(error):
                    raise
                # free tier throws 429 when we go too fast, waiting a bit longer each time helps
                self.sleep(self.retry_wait * attempt)
        seconds = time.perf_counter() - start

        usage = response.usage_metadata
        call = {
            "input_tokens": getattr(usage, "prompt_token_count", None) or 0,
            "output_tokens": getattr(usage, "candidates_token_count", None) or 0,
            "thinking_tokens": getattr(usage, "thoughts_token_count", None) or 0,
            "seconds": seconds,
            "retries": attempt,
        }
        self.calls.append(call)
        return response.text or "", call

    def generate_json(self, prompt):
        return parse_json(self.generate(prompt))

    def generate_json_call(self, prompt):
        text, call = self.generate_call(prompt)
        # None instead of raising on bad json, the tokens were still spent and need counting
        try:
            return parse_json(text), call
        except ValueError:
            return None, call

    def total_cost(self):
        total = 0
        for call in self.calls:
            total += call_cost(call)
        return total


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m agentjudge.llm")
    parser.add_argument("prompt")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args(argv)

    llm = GeminiClient(model=args.model)
    print(llm.generate(args.prompt))
    call = llm.calls[-1]
    print(
        f"model={llm.model} input_tokens={call['input_tokens']} "
        f"output_tokens={call['output_tokens']} thinking_tokens={call['thinking_tokens']} "
        f"seconds={call['seconds']:.2f} cost_usd={llm.total_cost():.6f}"
    )


if __name__ == "__main__":
    main()
