# Agent-Judge-Pipeline

A LangGraph pipeline where a planner splits a task into parts, workers answer the parts in parallel, and a judge scores the final answer. Later I break workers on purpose (0%, 20% and 40% of calls fail) to see how much of the work still gets done with retries and fallbacks, and I check the judge against my own labels.

Status: day 1 of 5. So far there's the Gemini client, the task set and CI. The graph itself starts on day 2.

## Tasks

`data/tasks.jsonl` has 40 tasks, 10 in each of 4 categories:

| Category | Example |
|---|---|
| explain | Explain how DNS turns a domain name into an IP address, covering the resolver, root servers, TLD servers and caching with TTLs. |
| compare | Compare TCP and UDP: connection setup, reliability, ordering, and which one video calls, file downloads and online games use and why. |
| plan | Plan an A/B test for a new checkout button on an e-commerce site: hypothesis, primary metric, sample size reasoning, duration and what could go wrong. |
| diagnose | A SQL query that joins orders to customers returns more rows than there are orders. Explain the likely causes and how to fix the query. |

Most tasks name the parts the answer should cover, so the planner has something to split and the judge has something to check. The set is fixed before the first real run and won't change after I see results. The tasks were drafted with AI assistance.

`python -m agentjudge.tasks` prints the counts.

## LLM client

`agentjudge/llm.py` wraps Gemini 3.5 Flash-Lite (the same client as my RAG-Search-Eval repo). Every call records input, output and thinking tokens plus seconds, so cost and latency per task can be reported later. It retries rate limits and server errors and gives up straight away on other 4xx errors. `generate_json` pulls JSON out of a reply even when the model wraps it in a code fence or adds a sentence around it, because the planner and judge will both answer in JSON.

Tests use a fake client, so CI never needs a key.

## Run it

```
pip install -r requirements-dev.txt
ruff check .
pytest -q
```

With a key:

```
export GEMINI_API_KEY=...
python -m agentjudge.llm "Reply with exactly: pipeline ok"
```

The `smoke` workflow (Actions tab, run by hand) does the same call with the repo's `GEMINI_API_KEY` secret.

## Credits

- [langchain-ai/langgraph](https://github.com/langchain-ai/langgraph) (MIT) for the orchestrator-worker pattern with the Send API.
- [langchain-ai/open_deep_research](https://github.com/langchain-ai/open_deep_research) (MIT) for the older multi-agent design: a supervisor handing parts of a question to parallel researchers. Its last commit was in August 2026.
- Gemini 3.5 Flash-Lite through the [google-genai](https://github.com/googleapis/python-genai) SDK.

Built with AI coding assistance. The design decisions below are mine.

## Decisions & what I'd change

<!-- Write this yourself, 150-250 words. Some prompts:
- Why a planner + parallel workers + judge instead of one big prompt? What does each extra LLM call cost?
- Why these 40 tasks and 4 categories? Which category do you expect the pipeline to be worst at?
- Why fix the task set before the first run?
- Why ask the planner and judge for JSON, and what should happen when the JSON is broken?
- Why only retry 429 and 5xx errors?
-->
