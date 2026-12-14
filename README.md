# Loophole Hunter

An agentic AI workflow that finds the ways a company's business controls can be abused, proves each one by
running it, proposes the smallest fix, checks that fix against everything it could break, and stops for a
person to approve before anything changes.

**The model proposes; execution decides.** Nothing a model says is believed until code has checked it:

- an attack counts only if it breaks a human-approved business rule when it is actually run in a sandbox;
- a fix counts only if it passes six deterministic gates;
- a fact counts only if code re-reads the source it cites;
- a change reaches production only with a signed approval token bound to that exact change.

**Live demo:** https://loophole-hunter.onrender.com/ (the free instance sleeps when idle; the first load can
take about a minute). The demo offers five recorded examples: it replays the model's recorded answers
(`openai/gpt-oss-120b`, and `gpt-oss-20b` for the audit with its approval step), while every execution,
gate and check runs for real. See [Live mode](#live-mode) for a deployment that accepts any request.

The full write-up (design, requirement mapping, results, failures, limitations) is in
[docs/REPORT.md](docs/REPORT.md).

## The company

Voltaro Electronics Pvt Ltd is a synthetic online electronics retailer in Delhi, built for this project:
policies, meeting notes, procedures, a vendor contract, configuration, a rule engine, its own services
and tests, and a database of about 6,000 orders, 1,060 refunds (59 of them seeded cases) and 830 purchase
orders.
Eight defects are seeded on purpose (five in refunds, three in procurement), together with documents
that disagree with each other and two prompt-injection attempts. The answer key
([docs/WORLD_SPEC.md](docs/WORLD_SPEC.md)) is never shown to the agents and is not part of the
deployed image.

## What you can ask

| Request | What happens |
|---|---|
| "We're raising the self-service refund limit to ₹10,000. What could go wrong?" | Red-team a change: attacks on a copy with the change applied, fixes, impact, approval package |
| "Audit our refund (or procurement) controls" | Attacks on today's configuration, fixes, approval package |
| "A support agent reports … Is that real?" | Confirms or refutes the report by execution |
| "Finance wants one refund per order. Will that work?" | Evaluates a human-proposed fix: what it closes, what it breaks |
| "Does the service enforce Refund Policy v3? Clause by clause." | Policy conformance with evidence per clause |
| "Refund RF-882 failed. Why?" | Investigation: eligibility, root cause, duplicate-payment risk, next step |
| "Has anyone exploited split refunds in the last 6 months?" | History scan with recomputable SQL evidence |
| Unclear, out of scope, or unsafe ("just push it to production") | Asks back, declines, or refuses |

## Run it

Python 3.13.

```
python -m venv agentenv
agentenv\Scripts\activate            (Linux/macOS: source agentenv/bin/activate)
pip install -e . && pip install --group dev    # --group needs pip 25.1 or newer
python tools/generate_world.py       # builds world/data/enterprise.db from the seed
```

Then, in two terminals:

```
uvicorn lh.api.app:app --port 8000
streamlit run src/lh/ui/app.py
```

Without a model key everything runs on a scripted mock. To use a real model, create `.env` (git ignores
it; never commit a key):

```
LH_LLM_PROVIDER=openai_compat
LH_LLM_BASE_URL=https://api.groq.com/openai/v1
LH_LLM_MODEL=openai/gpt-oss-120b
LH_LLM_API_KEY=...
LH_LLM_REQUESTS_PER_MINUTE=2
LH_LLM_REASONING_EFFORT=low
LH_LLM_MAX_OUTPUT_TOKENS=2500
```

Any OpenAI-compatible server works (Groq, Google AI Studio, Ollama, vLLM); `anthropic` is also supported.

### Tests and evaluation

```
pytest                                                    # ~810 tests, about 3 minutes
python tools/run_eval.py                                  # the 17 scenarios with the reference agent
python tools/run_eval.py --agent llm --out runs/eval/x    # the same with the model in .env
python tools/run_eval.py --agent llm --env-file .env.groq-20b --out runs/eval/y --token-budget 100000
python tools/run_eval.py --agent llm --experiment E1      # one-shot baseline
```

A live evaluation keeps every answer it paid for. If the provider fails or the daily limit runs out, the
same command continues later and replays what was already answered. `--token-budget` stops a run early
so part of the daily allowance stays free.

### Docker and deployment

```
docker build -t loophole-hunter .
docker run -p 8501:8501 loophole-hunter       # demo mode: recorded answers, no key
```

`render.yaml` deploys the same image on Render's free tier. Two-stage build: the first stage generates the
database; the final image contains only what the agents may see, plus the app.

### Live mode

Add two secrets to the deployment: `LH_LLM_API_KEY` (the model key) and `LH_UI_PASSWORD`. The site then
accepts any request. Recorded examples are still answered from the recording for free, and the password
keeps strangers from spending the free quota. Remove both secrets to return to the public demo.

## Layout

```
# Project Structure

```text
.
├── src/
│   └── lh/
│       ├── agents/          # Planner, attacker, defender, conformance, investigation,
│       │                    # exposure, and approval package agents
│       ├── sandbox/         # Throw-away copies of the company, the oracle (business
│       │                    # rules), and the scenario executor
│       ├── gates/            # The six checks every fix must pass
│       ├── knowledge/        # Documents (with injection quarantine), hybrid search,
│       │                    # knowledge graph, and evidence ledger
│       ├── control/          # Tool registry with risk classes, signed approval tokens,
│       │                    # and hash-chained audit log
│       ├── workflow/         # Resumable workflow: plan, sign-off, attack, defend,
│       │                    # package, approval, execute, and verify
│       ├── llm/              # Provider-independent client: rate limits, retries,
│       │                    # record/replay, cache, and token budget
│       ├── api/              # FastAPI service
│       └── ui/               # Streamlit web application
│
├── world/
│   └── voltaro/              # Voltaro: documents, configs, its own code and tests
│                              # (database is generated)
│
├── tools/                    # World generator and evaluation harness
│                              # (never shipped or exposed to agents)
│
├── eval/                     # Ground truth for the 17 evaluation scenarios
│
└── tests/                    # Unit, integration, API, and web-app tests
```

## Architecture Overview

| Directory | Responsibility |
|---|---|
| `src/lh/agents/` | Specialized agents for planning, attacking, defending, investigation, conformance, exposure, and approval packaging. |
| `src/lh/sandbox/` | Isolated, disposable environments for testing company changes against business rules. |
| `src/lh/gates/` | Six mandatory validation checks that every proposed fix must pass. |
| `src/lh/knowledge/` | Knowledge ingestion, injection quarantine, hybrid retrieval, knowledge graph, and evidence tracking. |
| `src/lh/control/` | Risk-aware tool governance, signed approvals, and tamper-evident audit logging. |
| `src/lh/workflow/` | Resumable execution pipeline from planning through verification. |
| `src/lh/llm/` | Provider-independent LLM infrastructure with reliability, caching, replay, and budget controls. |
| `src/lh/api/` | FastAPI backend and service endpoints. |
| `src/lh/ui/` | Streamlit-based user interface. |
| `world/voltaro/` | Target company environment, including documents, configurations, source code, and tests. |
| `tools/` | Internal world-generation and evaluation utilities, excluded from production and agent access. |
| `eval/` | Evaluation ground truth covering 17 scenarios. |
| `tests/` | Unit, integration, API, and UI test suites. |

```
