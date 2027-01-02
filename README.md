# Agent-Judge-Pipeline

A LangGraph pipeline where a planner splits a task into parts, workers answer the parts in parallel, and a judge scores the final answer. Later I break workers on purpose (0%, 20% and 40% of calls fail) to see how much of the work still gets done with retries and fallbacks, and I check the judge against my own labels.

Status: day 4 of 5. The planner, parallel workers and judge run as a LangGraph graph, and workers can be made to fail on purpose. The full failure-rate comparison comes on day 5.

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

`agentjudge/llm.py` wraps Gemini 3.5 Flash-Lite (the same client as my RAG-Search-Eval repo). Every call records input, output and thinking tokens plus seconds, so cost and latency per task can be reported later. It retries rate limits and server errors and gives up straight away on other 4xx errors. The daily free-tier limit (500 requests a day for this model) isn't retried either, since it only resets the next day. `generate_json` pulls JSON out of a reply even when the model wraps it in a code fence or adds a sentence around it, because the planner and judge will both answer in JSON.

Tests use a fake client, so CI never needs a key.

## The graph

```mermaid
flowchart LR
    S([task]) --> P[planner]
    P -- Send x N --> W1[worker 1]
    P -- Send x N --> W2[worker 2]
    P -- Send x N --> W3[worker ...]
    W1 --> Y[synthesizer]
    W2 --> Y
    W3 --> Y
    Y -- most parts missing --> F[fallback]
    Y --> J[judge]
    F --> J
    J --> E([answer + scores])
```

`agentjudge/graph.py` has five nodes.

The planner asks Gemini to split the task into 2 to 5 parts, each with a title and an instruction, as JSON. If the JSON is broken or has fewer than 2 usable parts, the task goes to one worker as a single "Answer" part and the run is marked `plan_ok: false`. More than 5 parts get cut to the first 5.

Workers get started with LangGraph's `Send`, one per part, and run at the same time (up to 5 at once). Each worker sees the whole task and the list of all part titles, so it knows what the others cover, and writes only its own part in at most 150 words. A worker that errors or returns nothing gets retried (see below). If it still fails, the run carries on without that section.

The synthesizer puts the sections back in plan order under `##` headings. It doesn't call the LLM. Stitching is cheap to do in code, and the judge scores what the sections say. If some sections are missing, it adds a last line saying which ones, so neither the reader nor the judge mistakes a partial answer for a whole one.

Workers run in threads and share one client, so every node keeps its own token counts and seconds in the graph state instead of reading the client's last call. That gives tokens, cost and LLM calls per task.

## The judge

After the synthesizer, `agentjudge/judge.py` makes one more Gemini call that grades the answer against `eval/rubric.md`. I label answers with the same file, so we're both working from the same text. It scores coverage, correctness, clarity and overall from 1 to 5, plus pass or fail:

```
{"reason": "...", "coverage": 4, "correctness": 5, "clarity": 4, "overall": 4, "pass": true}
```

The reason comes first so the model reasons before it picks numbers.

- Bad JSON, a missing field or a score outside 1-5: the verdict is marked `ok: false` and the reply text is kept. The tokens still count.
- The call raises an error: `ok: false` with the error, and the run carries on.
- Empty answer: scored 1 and fail without calling the model.

The judge call is part of the cost per task. `judge_cost_usd` also shows it on its own.

## Running the pipeline

```
export GEMINI_API_KEY=...
python -m agentjudge.run --tasks t001,t002
python -m agentjudge.run --limit 5
python -m agentjudge.run            # all 40
```

It prints one line per task (parts done, seconds, cost, judge score) and writes every run to `results/pipeline_runs.jsonl` and the totals to `results/pipeline_summary.json`. If the planner call fails for one task, that task is logged as an error and the rest still run. If any task errors (a bad key, or the free tier's daily request limit), the command exits with an error after writing the files, so the workflow commits nothing.

Each call records how many retries it needed (`retries`). When the planner falls back, the first 2000 characters of its reply are saved as `plan_raw` so I can see what broke.

The `pipeline` workflow (Actions tab, run by hand) runs it with the repo secret, makes the label sheet if there isn't one yet, and commits the results files and `eval/`.

## Breaking workers on purpose

`agentjudge/faults.py` makes worker calls fail at a set rate. The failure happens before the Gemini call, so a fake failure costs nothing. Whether a call fails depends only on the seed, the task, the part and the attempt number, so the same seed breaks the same calls every time, whatever order the threads run in.

With recovery on (the default):

- Retries: each worker gets up to 2 more attempts, with no wait. Real errors are retried too, except 4xx errors other than 429, which would fail the same way again.
- Fallback: if more than half the parts are still missing after retries, one worker answers the whole task as a single "Answer" section, like the planner fallback. It can be made to fail too.
- Partial results: if half or fewer are missing, the answer ships with the sections that worked and a note listing the missing ones.

Each task ends with a status:

| status | meaning |
|---|---|
| complete | every planned part answered |
| fallback | the fallback worker answered the whole task |
| partial | some parts answered, the rest listed as missing |
| failed | nothing answered, the judge scores it 1 without a call |

Completion rate counts complete and fallback tasks, with a Wilson 95% interval. The summary also has attempts, injected failures, parts saved by a retry, and judge pass rate and mean score per status, which shows whether the judge notices missing sections.

```
python -m agentjudge.run --failure-rate 0.4                  # retries + fallback
python -m agentjudge.run --failure-rate 0.4 --no-recovery    # one attempt, no fallback
python -m agentjudge.run --failure-rate 0.2 --seed 2 --worker-retries 1
```

Runs with failures write to `results/faults/`, e.g. `rate40_off_runs.jsonl` and `rate40_off_summary.json`, so they never overwrite the normal run. The `pipeline` workflow takes `failure_rate`, `recovery` and `seed` as inputs.

## Checking the judge against my labels

`python -m agentjudge.labels make` picks 8 answers per category (32 in all) and writes three files. It won't write anything from a run with fewer than 30 answers or with answers the judge never scored, since the first sheet it writes is the one I label.

- `eval/judge_labels_to_do.csv`: the sheet I fill in with pass and score.
- `eval/judge_label_answers.md`: the tasks and answers to read. The judge's scores are left out so I'm not anchored by them.
- `eval/judge_label_set.jsonl`: a frozen copy of those answers with the judge's verdicts, so later runs don't change what I labelled.

If the sheet already exists, nothing is written, so my labels never get overwritten. The judge's scores are also in `results/` and in the pipeline workflow log, so I stay out of both until I'm done labelling.

After labelling, `python -m agentjudge.labels agree` (or the `agreement` workflow) writes `results/judge_agreement.json`.

- Pass agreement: how often the judge and I give the same pass or fail.
- Kappa: the same thing after taking out the agreement expected by luck. 1 is perfect, 0 is no better than chance.
- Within 1: how often the judge's overall score is at most 1 point from mine.

If most answers pass, a judge that passes everything would still agree with me most of the time. Kappa would be close to 0 for that judge, which is why I report it next to plain agreement.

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
- Why join the sections in code instead of asking the LLM to write the final answer?
- What should happen when the planner returns a bad plan? Is one worker on the whole task the right fallback?
- Why a separate pass/fail and a 1-5 score? Which one should agreement be judged on?
- Why hide the judge's scores from the label sheet?
- The judge is the same model as the workers. What bias could that cause, and how would you check?
- Why inject failures before the LLM call instead of after it? What does that leave untested?
- Why write the retry loop by hand instead of using LangGraph's RetryPolicy on the worker node?
- Why send the task to the fallback only when more than half the parts are missing?
- Should a partial answer with a "missing sections" note count as completed? Why or why not?
-->
