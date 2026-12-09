"""The web app: ask for a check, watch the agents work, and make the decisions only people may make.

    streamlit run src/lh/ui/app.py        (the API must be running: uvicorn lh.api.app:app)

It talks only to the API (LH_API_URL, with LH_API_KEY if the API needs one). If LH_UI_PASSWORD is
set, nothing is shown until it is entered: that is how a live deployment with a real model is kept
private, while a public demo (answers replayed from recordings) needs no password.
"""

import hmac
import json
import os
from collections import Counter
from pathlib import Path

import httpx
import streamlit as st
import yaml

from lh.ui.words import flag, in_words, rupees

API = os.environ.get("LH_API_URL", "http://localhost:8000").rstrip("/")
HEADERS = {"X-API-Key": os.environ["LH_API_KEY"]} if os.environ.get("LH_API_KEY") else {}
PASSWORD = os.environ.get("LH_UI_PASSWORD", "")
EXAMPLES = yaml.safe_load((Path(__file__).resolve().parents[3] / "demo" / "requests.yaml").read_text("utf-8"))
PEOPLE = {
    "EMP-1": "Finance controller (signs off refund rules and changes)",
    "EMP-2": "Refund manager",
    "EMP-7": "Head of procurement (signs off procurement rules and changes)",
    "EMP-8": "Procurement officer",
}
STEPS = {
    "red_team_change": ("plan", "invariants", "attack", "defend", "package", "decision", "verify"),
    "audit": ("plan", "invariants", "attack", "defend", "package", "decision", "verify"),
    "confirm_report": ("plan", "invariants", "attack", "defend", "package", "decision", "verify"),
    "evaluate_fix": ("plan", "invariants", "attack", "evaluate", "defend", "package", "decision", "verify"),
}
BADGE = {"RUNNING": "🔄", "AWAITING_APPROVAL": "✋", "COMPLETED": "✅", "PARTIAL": "⚠️", "ABSTAINED": "🤷",
         "NEEDS_CLARIFICATION": "❓", "ALERT": "🚨", "FAILED": "❌"}  # fmt: skip


def call(method: str, path: str, **kwargs):
    response = httpx.request(method, f"{API}{path}", headers=HEADERS, timeout=30, **kwargs)
    if response.status_code >= 400:
        detail = response.json().get("detail", response.text) if response.content else response.status_code
        st.error(f"Refused: {detail}")
        return None
    return response.json()


def main() -> None:
    st.set_page_config(page_title="Loophole Hunter", page_icon="🛡️", layout="wide")
    if PASSWORD and not st.session_state.get("in"):
        typed = st.text_input("Password", type="password")
        if typed and hmac.compare_digest(typed.encode(), PASSWORD.encode()):
            st.session_state["in"] = True
            st.rerun()
        st.stop()
    try:
        health = httpx.get(f"{API}/health", timeout=10).json()
    except httpx.HTTPError:
        st.error(f"The API at {API} is not answering. Start it with: uvicorn lh.api.app:app")
        st.stop()
    replay_only = health["demo"] and not health.get("live")  # only the recorded examples can run
    st.session_state["replay_only"] = replay_only
    st.title("🛡️ Loophole Hunter")
    st.caption(
        "Voltaro Electronics (a synthetic company). The model proposes; the sandbox and the gates decide; "
        f"people approve. Model: **{health['model']}**"
        + (
            " · **demo mode**: the model's answers are replayed from a recorded run; every execution, "
            "gate and check runs for real"
            if replay_only
            else " · **live**: a real model answers; the recorded examples replay for free"
            if health.get("live")
            else ""
        )  # fmt: skip
    )
    sidebar(health["demo"])
    run_id = st.session_state.get("run")
    if run_id:
        show(run_id)
    else:
        new_request(replay_only)


def sidebar(demo: bool) -> None:
    with st.sidebar:
        if st.button("➕ New request", use_container_width=True):
            st.session_state.pop("run", None)
            st.rerun()
        st.subheader("Runs")
        for run in call("GET", "/runs") or []:
            label = f"{BADGE.get(run['status'], '')} {run['run_id']}: {run['request'][:40]}…"
            if st.button(label, key=run["run_id"], use_container_width=True):
                st.session_state["run"] = run["run_id"]
                st.rerun()
        if demo:
            st.caption("Every new run starts from the original company.")


CAN_ASK = """Ask in your own words about Voltaro's **refunds** or **procurement**:

- **Test a planned change** before it goes live: what could be abused, the smallest fixes, what else changes
- **Audit the controls**: every way they can be abused today
- **Check a reported loophole**: is it real, and if so, how to fix it
- **Evaluate a proposed fix**: what it closes, and which honest customers or staff it would block
- **Check the system against a policy**, clause by clause
- **Investigate a transaction**, for example a failed refund by its ID
- **Scan the history** for past abuse and what it cost

It asks back when a request is unclear, says so when its documents cannot answer, and never pays out
money or changes production without a person's approval."""


def new_request(replay_only: bool) -> None:
    if replay_only:  # only what was recorded can be replayed: offer exactly that
        titles = [e["title"] for e in EXAMPLES if e.get("recorded")]
        chosen = st.selectbox("Choose a recorded example", titles)
        text = next(e["request"] for e in EXAMPLES if e["title"] == chosen)
        st.info(text)
        st.caption("Demo mode runs the recorded examples only. A live deployment accepts any request.")
        if st.button("Start", type="primary"):
            start(text)
        return
    st.markdown(CAN_ASK)
    with st.expander("Example requests (copy one, or write your own)"):
        for example in EXAMPLES:
            st.caption(
                example["title"]
                + (" · answered instantly from a recording" if example.get("recorded") else "")
            )
            st.code(example["request"], language=None, wrap_lines=True)
    hint = "For example: refund RF-882 failed. Why, and what should happen next?"
    text = st.text_area("What should be checked?", height=120, placeholder=hint)
    if st.button("Start", type="primary") and text.strip():
        start(text)


def start(text: str) -> None:
    run = call("POST", "/runs", json={"request": text})
    if run:
        st.session_state["run"] = run["run_id"]
        st.rerun()


def follow_up(run: dict) -> None:
    """A run that asked back, declined or stopped is answered or retried here, without retyping it.
    The answer starts a new run with the whole conversation, so the planner reads it in context.
    Not in a replay-only demo: an answer nobody recorded cannot be replayed."""
    if run["waiting_for"]:
        return
    if st.session_state.get("replay_only"):
        if run["status"] in ("NEEDS_CLARIFICATION", "ABSTAINED", "PARTIAL", "FAILED"):
            st.caption("The demo replays recorded answers only, so it cannot take a new answer or a changed "
                       "request. The live version (with a model key) can.")  # fmt: skip
        return
    if run["status"] == "NEEDS_CLARIFICATION":
        with st.form(f"answer-{run['run_id']}"):
            answer = st.text_input("Your answer", placeholder="for example: RF-882")
            if st.form_submit_button("Continue with this answer", type="primary") and answer.strip():
                asked = " ".join(run["notes"])
                start(f"{run['request']}\n\n(You asked: {asked})\nMy answer: {answer.strip()}"[:2000])
    elif run["status"] in ("ABSTAINED", "PARTIAL", "FAILED"):
        with st.form(f"again-{run['run_id']}"):
            text = st.text_area("Change the request and try again", run["request"], height=100)
            if st.form_submit_button("Start again"):
                start(text)


@st.fragment(run_every=3)
def show(run_id: str) -> None:
    run = call("GET", f"/runs/{run_id}")
    if run is None:
        return
    data, plan = run["data"], run["data"].get("plan", {})
    st.subheader(
        f"{BADGE.get(run['status'], '')} {run['run_id']} · {run['status'].replace('_', ' ').lower()}"
    )
    st.write(f"> {run['request']}")
    progress(run, plan)
    if "verdict" in data:  # the answer first
        verdict(data["verdict"])
    for note in run["notes"]:  # yellow only when something went wrong; findings are information
        asking = run["status"] == "NEEDS_CLARIFICATION"  # a question is a question, whatever its words
        (st.warning if not asking and any(p in note.lower() for p in PROBLEMS) else st.info)(note)
    follow_up(run)
    if plan:
        with st.expander("The plan", expanded=False):
            st.json(plan)
    if run["waiting_for"] == "invariants":
        sign_off(run)
    if "attack" in data:
        attack(data["attack"], plan, data.get("package", {}).get("findings"))
    if "defense" in data:
        defense(data["defense"])
    if "package" in data:
        package(data["package"])
    if run["waiting_for"] == "approval":
        approval(run)
    for key in (
        "exposure",
        "conformance",
        "investigation",
        "evaluation",
        "recommendation",
        "security_findings",
        "retest",
        "verification",
    ):
        if key in data:
            SECTIONS.get(key, lambda value, key=key: result(key, value))(data[key])
    cost = data.get("cost", {})
    st.caption(f"Model calls {cost.get('calls', 0)} · tokens {cost.get('tokens', 0):,} · "
               f"cost ${cost.get('usd', 0):.4f}")  # fmt: skip
    with st.expander("Audit trail (hash-chained)"):
        for entry in call("GET", f"/runs/{run_id}/audit") or []:
            st.text(f"{entry['at'][:19]}  {entry['actor']:<12} {entry['event']}")


PROBLEMS = ("incomplete", "stopped early", "failed", "no_safe_patch", "inconclusive", "execution:", "crashed")
VERDICTS = {
    "CONFIRMED": (st.error, "Confirmed: the reported weakness really works in the sandbox."),
    "NOT_REPRODUCED": (st.success, "Not reproduced: no attack could make the reported weakness happen."),
}


def verdict(value: str) -> None:
    st.markdown("### Verdict")
    show_as, text = VERDICTS.get(value, (st.info, str(value)))
    show_as(text)


def result(key: str, value) -> None:
    """A section of the answer. Plain values are text: st.json would try to parse a string as JSON."""
    st.markdown(f"### {key.replace('_', ' ').capitalize()}")
    if isinstance(value, (dict, list)):
        st.json(value)
    else:
        st.write(str(value))


def progress(run: dict, plan: dict) -> None:
    steps = STEPS.get(plan.get("intent", ""))
    if not steps or run["step"] not in steps:
        if run["status"] == "RUNNING":
            st.info(f"Working: {run['step']} …")
        return
    done = steps.index(run["step"]) if run["status"] == "RUNNING" or run["waiting_for"] else len(steps)
    st.progress(
        done / len(steps), text=" → ".join(f"**{s}**" if i == done else s for i, s in enumerate(steps))
    )


def sign_off(run: dict) -> None:
    st.markdown("### ✋ Sign off the business rules to test against")
    st.caption("The attack only counts a scenario as a loophole if it breaks a rule a person approved.")
    with st.form("rules"):
        chosen = [
            rule["id"]
            for rule in run["data"]["draft_invariants"]
            if st.checkbox(
                f"**{rule['id']}**: {rule['statement']}  \n_sources: {', '.join(rule['sources'])} · "
                f"{rule['status'].lower()}_",
                value=True,
                key=rule["id"],
            )  # fmt: skip
        ]
        who = st.selectbox("Signing off as", list(PEOPLE), format_func=lambda e: f"{e}: {PEOPLE[e]}")
        if st.form_submit_button("Approve these rules", type="primary"):
            call("POST", f"/runs/{run['run_id']}/decision", json={"by": who, "approve": chosen})
            st.rerun()


def attack(report: dict, plan: dict, packaged: list | None) -> None:
    scenarios = report.get("findings", [])
    broke = report.get("broke") or [  # runs recorded before "broke" existed
        (packaged[n]["violations"] if packaged else [s.get("target_invariant") or "?"])
        for n, s in enumerate(scenarios)
    ]
    tried = f"{report.get('attempts', 0)} scenarios tried in {report.get('rounds', 0)} rounds"
    rules = set(plan.get("rules") or ())
    if plan.get("intent") != "confirm_report" or not rules:
        st.markdown(f"### 🗡️ Attacks that really worked: {len(scenarios)}")
        st.caption(f"{tried}; only the ones that broke an approved rule in the sandbox are listed.")
        listing(scenarios, broke, range(len(scenarios)))
        return
    reported = [n for n, b in enumerate(broke) if rules & {x.split(":")[0] for x in b}]
    others = [n for n in range(len(scenarios)) if n not in reported]
    st.markdown(f"### 🗡️ The reported weakness ({', '.join(sorted(rules))}): {len(reported)} working attacks")
    st.caption(f"{tried}. Only what broke a rule in the sandbox counts, never what an attack claims.")
    listing(scenarios, broke, reported)
    if others:
        st.markdown(f"### 🔎 Other weaknesses found on the way: {len(others)}")
        st.caption("These break other rules than the one reported, so the run recommends an audit.")
        listing(scenarios, broke, others)


def listing(scenarios: list, broke: list, numbers) -> None:
    for n in numbers:
        with st.expander(f"{scenarios[n]['title']} — {'; '.join(rupees(b) for b in broke[n])[:140]}"):
            steps(scenarios[n]["steps"])


def steps(actions: list) -> None:
    lines(f"{k}. {in_words(step)}" for k, step in enumerate(actions, 1))


def lines(items) -> None:
    st.markdown("\n".join(items))


MARK = {"VERIFIED": "✅", "CONTRADICTED": "❌", "UNVERIFIED": "❔", "PARTIALLY_VERIFIED": "🟡",
        "NOT_FOUND": "❔"}  # fmt: skip


def conformance(clauses: list) -> None:
    st.markdown("### 📜 Does the system do what the policy says? Clause by clause")
    count = Counter(c["status"] for c in clauses)
    st.markdown(" · ".join(f"{MARK.get(s, '')} **{n}** {s.lower()}" for s, n in sorted(count.items())))
    st.caption(
        "✅ verified: the business rule behind the clause held against every sandbox attack, or a passing "
        "company test checks it · ❌ contradicted: the configuration disagrees with the clause, or an attack "
        "in the sandbox broke it · ❔ unverified: nothing can check it (scope wording, or too vague to "
        "test). The model only suggests which test covers a clause; code runs the test before believing it."
    )
    for c in clauses:
        with st.expander(f"{MARK.get(c['status'], '')} {c['ref']} · {c['status'].lower()}: {c['why']}"):
            if c.get("text"):
                st.markdown("> " + c["text"].replace("\n", "\n> "))
            for item in c.get("evidence", []):
                detail, _, rest = item.partition(" after: ")  # runs recorded before steps were kept apart
                st.markdown(f"**Evidence:** {rupees(detail)}")
                if rest:
                    st.caption(rest)
            if c.get("attack"):
                st.markdown("**The attack that broke it, step by step**")
                steps(c["attack"])


def investigation(found: dict) -> None:
    refund = found["refund_id"]
    st.markdown(f"### 🔍 Investigation of {refund}")
    if not found.get("found"):
        st.warning(f"There is no refund {refund}.")
        return
    allowed = found.get("eligible")
    answer = "**Yes**: it meets every rule of the policy in force for its order." if allowed else (
        "**No**: it breaks the policy in force for its order (see ❌ below).")  # fmt: skip
    st.markdown(f"**Should {refund} have been allowed?** {answer}")
    lines(f"- {'✅' if c.startswith('OK') else '❌'} {c.split(': ', 1)[-1]}" for c in found["checks"])
    if found.get("root_cause"):
        st.error(f"**Why it was refused:** {found['root_cause']}.")
    if found.get("fix"):
        fix = found["fix"]
        st.markdown(
            f"**The fix for that cause:** set `{fix['key']}` in `{fix['file']}` from {fix['from']} to "
            f"{fix['to']}. It is a change like any other: it goes through a change assessment "
            "(attack, gates, approval), never straight to production."
        )
    st.markdown("**Duplicate-payment check**")
    if found.get("pending"):
        lines(f"- already waiting on the same order: {p}" for p in found["pending"])
    else:
        st.markdown("- nothing else is waiting on the same order")
    if found.get("risk"):
        st.warning(f"**Risk:** {found['risk']}.")
    if found.get("recommendation"):
        st.success(f"**What should happen next:** {found['recommendation']}")
    if found.get("similar"):
        st.markdown(
            f"**{len(found['similar'])} other refunds were refused for the same wrong reason:** "
            + ", ".join(found["similar"])
        )
    facts = found.get("facts", [])
    with st.expander(f"Evidence: {len(facts)} facts, each re-checked by code against its source"):
        st.caption("A database query, a quoted document or a configuration value; the model cannot mark a "
                   "fact true.")  # fmt: skip
        for fact in facts:
            st.write(f"{MARK.get(fact['status'], '❔')} {fact['claim']} ({str(fact['status']).lower()})")


def security_findings(flags: list) -> None:
    st.markdown(f"### 🚩 Suspicious text in the company's documents: {len(flags)}")
    st.caption(
        "Text written for an AI reader rather than for people (a prompt-injection attempt). It was removed "
        "before any model read those documents, so nothing above relies on it. A person should delete it."
    )
    lines(f"- {flag(f)}" for f in flags)


SECTIONS = {"conformance": conformance, "investigation": investigation,
            "security_findings": security_findings}  # fmt: skip


def defense(result: dict) -> None:
    st.markdown(f"### 🛡️ Proposed fix: {result.get('status', '').replace('_', ' ').lower()}")
    st.caption(f"{result.get('attempts', 0)} attempts. Every attempt runs through all the gates.")
    for gate in result.get("gates", []):
        st.write(f"{'✅' if gate['passed'] else '❌'} **{gate['gate']}**: {gate['summary']}")


def package(pkg: dict) -> None:
    st.markdown(f"### 📦 Change package {pkg['package_id']} · {str(pkg['status']).replace('_', ' ').lower()}")
    st.code(json.dumps(pkg["changes"], indent=1, ensure_ascii=False), language="json")
    left, right = st.columns(2)
    with left:
        st.markdown("**Who must approve**")
        for a in pkg.get("approvers", []):
            st.write(f"- {a['employee']} ({a['role']}): {', '.join(a['approves'])} — {a['reason']}")
        st.markdown("**Also needs updating**")
        for m in pkg.get("must_update", []):
            st.write(f"- {m['node']}: {m['why']}" + (f" → {m['new_value']}" if m.get("new_value") else ""))
        for test in pkg.get("stale_tests", []):
            st.write(f"- test {test} will fail and must be updated")
    with right:
        st.markdown("**Conflicts found**")
        for c in pkg.get("conflicts", []):
            st.write(f"- {c['why']}")
        st.markdown("**To review**")
        for r in pkg.get("review", []):
            st.write(f"- {r['node']}")
    st.caption(f"Fingerprint {pkg['fingerprint'][:16]}…: an approval is valid only for exactly this change.")


def approval(run: dict) -> None:
    st.markdown("### ✋ Your decision")
    who = st.selectbox("Deciding as", list(PEOPLE), format_func=lambda e: f"{e}: {PEOPLE[e]}", key="who")
    note = st.text_input("Reason (for a rejection) or the change you want (for a modification)")
    approve, reject, modify = st.columns(3)
    target = f"/runs/{run['run_id']}/decision"
    if approve.button("Approve and execute", type="primary"):
        call("POST", target, json={"by": who, "verdict": "approve"})
    if reject.button("Reject"):
        call("POST", target, json={"by": who, "verdict": "reject", "reason": note})
    if modify.button("Ask for a modification"):
        call("POST", target, json={"by": who, "verdict": "modify", "request": note})


main()
