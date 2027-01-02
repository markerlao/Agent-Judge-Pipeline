import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import streamlit as st
from make_charts import completion_figure

from agentjudge import report
from agentjudge.faults import FaultInjector
from agentjudge.graph import AgentPipeline
from agentjudge.llm import GeminiClient
from agentjudge.tasks import TaskSet

STATUS_COLORS = {"complete": "green", "fallback": "blue", "partial": "orange", "failed": "red"}


@st.cache_data
def load_summaries():
    return report.load_summaries(ROOT)


@st.cache_data
def load_runs(name):
    return report.load_runs(name, ROOT)


def has_key():
    if not os.environ.get("GEMINI_API_KEY"):
        # st.secrets throws if there is no secrets file at all
        try:
            os.environ["GEMINI_API_KEY"] = st.secrets["GEMINI_API_KEY"]
        except (FileNotFoundError, KeyError):
            return False
    return bool(os.environ.get("GEMINI_API_KEY"))


def escape(text):
    # streamlit reads $...$ as maths, but inside code the backslash would show up
    pieces = re.split(r"(```.*?```|`[^`\n]*`)", text, flags=re.DOTALL)
    for index in range(0, len(pieces), 2):
        # the model sometimes escapes it itself, escaping twice shows the backslash
        pieces[index] = re.sub(r"(?<!\\)\$", r"\\$", pieces[index])
    return "".join(pieces)


def show_overview(summaries):
    st.title("Agent-Judge-Pipeline")
    st.caption("A planner, parallel workers and a judge, tested with injected worker failures.")
    if not summaries:
        st.info("No experiment results yet.")
        return
    fig = completion_figure(summaries)
    if fig:
        st.pyplot(fig, width="content")
    st.markdown(escape(report.markdown_table(report.table_rows(summaries))))


def count(number, word):
    return f"{number} {word}" if number == 1 else f"{number} {word}s"


def show_workers(record):
    st.subheader("Workers")
    for result in record["results"]:
        state = "ok" if result["ok"] else "failed"
        label = f"{result['title']}: {state} after {count(result['attempts'], 'attempt')}"
        if result["injected"]:
            label += f" ({result['injected']} injected)"
        # open the interesting ones: anything that broke or needed a retry
        with st.expander(label, expanded=not result["ok"] or result["attempts"] > 1):
            if result["ok"]:
                st.markdown(escape(result["text"]))
            else:
                st.error(result["error"])


def show_judge(verdict):
    st.subheader("Judge")
    if not verdict or not verdict["ok"]:
        st.warning(f"No verdict: {verdict['error'] if verdict else 'this run was not judged'}")
        return
    columns = st.columns(5)
    for column, key in zip(columns, ("overall", "coverage", "correctness", "clarity")):
        column.metric(key.capitalize(), f"{verdict[key]}/5")
    columns[4].metric("Pass", "yes" if verdict["pass"] else "no")
    st.write(escape(verdict["reason"]))


def show_record(record):
    if "error" in record:
        st.error(f"This task errored: {record['error']}")
        return
    st.subheader("Task")
    st.write(escape(record["prompt"]))
    st.badge(record["status"], color=STATUS_COLORS[record["status"]])

    st.subheader("Plan")
    if not record["plan_ok"]:
        st.caption("The planner reply was unusable, so one worker got the whole task.")
    st.markdown("\n".join(f"{n}. {escape(title)}" for n, title in enumerate(record["parts"], 1)))
    show_workers(record)
    if record["fallback_used"]:
        if record["status"] == "fallback":
            st.info("Most parts failed, so one fallback call answered the whole task.")
        else:
            st.warning("Most parts failed and the fallback call failed too.")

    # judge and stats before the long answer so they fit in one screen
    show_judge(record.get("judge"))

    st.subheader("Run stats")
    tokens = record["input_tokens"] + record["output_tokens"] + record["thinking_tokens"]
    columns = st.columns(5)
    columns[0].metric("Seconds", f"{record['seconds']:.1f}")
    columns[1].metric("Cost", f"${record['cost_usd']:.5f}")
    columns[2].metric("LLM calls", record["llm_calls"])
    columns[3].metric("Tokens", tokens)
    columns[4].metric("Retries", record["retries"])

    st.subheader("Final answer")
    # section headings shrunk, at full size they shout over the rest of the page
    answer = re.sub(r"^## ", "#### ", record["answer"], flags=re.MULTILINE)
    st.markdown(escape(answer) or "_empty_")


def pick(label, options, wanted, format_func):
    # a bad or missing query param just means the first item
    index = options.index(wanted) if wanted in options else 0
    return st.sidebar.selectbox(label, options, index=index, format_func=format_func)


def saved_mode(summaries):
    labels = {}
    for item in summaries:
        recovery = "on" if item["recovery"] else "off"
        rate = round(item["failure_rate"] * 100)
        if load_runs(item["name"]):
            labels[item["name"]] = f"{rate}% failure, recovery {recovery}"
    if not labels:
        st.info("No saved runs yet.")
        return
    name = pick("Config", list(labels), st.query_params.get("config"), labels.get)
    runs = {record["task_id"]: record for record in load_runs(name)}

    def task_label(task_id):
        record = runs[task_id]
        return f"{task_id} {record['category']} ({record.get('status', 'error')})"

    task_id = pick("Task", list(runs), st.query_params.get("task"), task_label)
    show_record(runs[task_id])


def live_mode():
    if not has_key():
        st.info("Live runs need a key: set GEMINI_API_KEY or add it to the Streamlit secrets.")
        return
    tasks = TaskSet.load()
    task_id = st.selectbox(
        "Task",
        [task["id"] for task in tasks],
        format_func=lambda i: f"{i} {tasks.get(i)['prompt'][:80]}",
    )
    rate = st.slider("Failure rate", 0.0, 0.6, 0.0, 0.1)
    recovery = st.checkbox("Recovery (retries and fallback)", value=True)
    seed = st.number_input("Seed", value=1, step=1)
    if st.button("Run"):
        st.session_state.pop("live_record", None)
        try:
            pipeline = AgentPipeline(
                GeminiClient(),
                faults=FaultInjector(rate, seed) if rate > 0 else None,
                worker_retries=2 if recovery else 0,
                use_fallback=recovery,
            )
            with st.spinner("Running the pipeline..."):
                st.session_state["live_record"] = pipeline.run(tasks.get(task_id))
        except Exception as error:  # noqa: BLE001
            st.error(f"Run failed: {error}")
    # kept in the session so touching a widget doesn't throw away a run we paid for
    if "live_record" in st.session_state:
        show_record(st.session_state["live_record"])


def main():
    st.set_page_config(page_title="Agent-Judge-Pipeline", layout="wide")
    summaries = load_summaries()
    show_overview(summaries)
    mode = st.sidebar.radio("Mode", ["Saved runs", "Run live"])
    if mode == "Saved runs":
        saved_mode(summaries)
    else:
        live_mode()


main()
