# Agent-Judge-Pipeline

A LangGraph pipeline where a planner splits a task into parts, workers answer the parts in parallel, and a judge scores the final answer. Later I break workers on purpose (0%, 20% and 40% of calls fail) to see how much of the work still gets done with retries and fallbacks, and I check the judge against my own labels.

Status: built over 5 days. Four of the six failure configs are measured. The 20% runs are still to do because the Gemini key hit the free tier's daily request limit partway through the first one.

![Run viewer](docs/img/app.png)

## Results

40 tasks per config, gemini-3.5-flash-lite for every node, seed 1, run on a GitHub Actions runner. Completed means every part was answered, or the fallback worker answered the whole task. Intervals are Wilson 95%.

| Injected failure | Recovery | Completed | 95% CI | Complete / fallback / partial / failed | Judge pass | Cost per task | Median s | p95 s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0% | on | 40/40 (1.00) | 0.91-1.00 | 40 / 0 / 0 / 0 | 0.97 | $0.00206 | 7.70 | 64.96 |
| 0% | off | 40/40 (1.00) | 0.91-1.00 | 40 / 0 / 0 / 0 | 0.97 | $0.00222 | 17.22 | 67.23 |
| 20% | on | not run yet | | | | | | |
| 20% | off | not run yet | | | | | | |
| 40% | on | 30/40 (0.75) | 0.60-0.86 | 30 / 0 / 10 / 0 | 0.75 | $0.00201 | 10.81 | 64.01 |
| 40% | off | 12/40 (0.30) | 0.18-0.45 | 12 / 0 / 26 / 2 | 0.28 | $0.00161 | 5.11 | 63.06 |

`python -m agentjudge.report` rebuilds this table from the summaries in `results/` and writes it to `results/failure_table.md`.

![Completion vs injected failure](docs/img/completion.png)

What the numbers say:

- With 40% of worker attempts failing, retries took completion from 0.30 to 0.75. The intervals don't overlap. 64 attempts were made to fail and 28 parts were saved by a retry. The fallback worker never ran, because no task lost more than half its parts once retries were on. Each of the 10 partial tasks was missing exactly one section.
- Recovery costs little. At 40% failure it added about $0.0004 per task, since an injected failure is raised before the Gemini call and costs nothing. The extra time comes from the retried calls: the median went from 5.1 s to 10.8 s.
- The judge notices missing sections. Complete answers had a mean overall score of 4.8 to 4.9 and passed 92% to 98% of the time. Partial answers averaged 2.0 to 2.8 and almost never passed, and failed tasks got 1.
- At 0% failure, recovery on and off did the same work, so the 7.7 s vs 17.2 s medians are noise. The spread most likely comes from the client waiting out the free tier's per-minute rate limit (31 and 34 retries), which would also explain why p95 sits around 65 s in every config.
- Cost is at the paid list price ($0.30 / $2.50 per 1M input / output tokens). The runs used the free tier, so nothing was actually billed.
- The planner fell back to one worker in 4 of 160 tasks, and the judge failed one complete answer at 0% failure in both runs.

![Judge score by task status](docs/img/judge_by_status.png)

![Cost and latency per config](docs/img/cost_latency.png)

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

## Run viewer

`app/main.py` is a Streamlit app. Saved runs needs no key: pick a config and a task to see the plan, each worker with its attempts and injected failures, the judge's scores and reason, the run stats and the final answer. Workers that failed or needed a retry open by default. Run live does the same for a new run with a failure rate, recovery switch and seed you pick, and needs `GEMINI_API_KEY` (or the key in Streamlit secrets).

```
pip install -r requirements.txt streamlit==1.69.0 matplotlib==3.11.2
streamlit run app/main.py
```

`?config=rate40_on&task=t003` in the URL picks a saved run. `app/requirements.txt` is the dependency list for Streamlit Community Cloud.

The `showcase` workflow (run by hand, no key needed) rebuilds the table, draws the charts with `scripts/make_charts.py`, starts the app, takes `docs/img/app.png` with Playwright and commits the images.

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
- Recovery took completion from 0.30 to 0.75 at 40% failure. Why did the fallback never run, and would a lower fallback threshold have helped?
- At 0% failure the two runs did identical work but their median time differs by more than 2x. What does that tell you about the latency numbers?
- The free tier's daily limit stopped the 20% runs. How would you plan the runs (or the budget) next time?
- Is a judge that passes 97% of complete answers useful? What would you change in the rubric so it separates good from okay?
-->
