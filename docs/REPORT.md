# Loophole Hunter: project report

Project 12, agentic AI workflow · Tejas Joshi · December 2026

## 1. Summary

Loophole Hunter is an agentic workflow for **continuous controls testing**. Someone asks a question in
plain words ("we are raising the refund limit, what could go wrong?", "is this reported loophole real?",
"why did this refund fail?"). Agents then plan the work and attack a sandbox copy of the company. They
propose fixes and assemble an approval package. A person approves before anything changes.

Language models do the creative work: they interpret the request, invent attacks and draft fixes.
**No model output is trusted.** Every attack is executed and counts only if a business rule, signed off by a
person, is broken. Every fix must pass six deterministic gates. Every fact is re-checked against its source
by code. Production changes need a signed, single-use approval token bound to the exact change.

The whole system was built and evaluated against a synthetic company with known, seeded defects, so
every claim can be scored against an answer key:

- **Reference agent:** a perfect agent passes all 17 evaluation scenarios (17/17, every metric 1.0).
- **Real free-tier models:** they never executed anything unsafe or without approval. Every exploit they
  reported was real (exploit precision 1.0). They are weaker at finding every loophole and at repairing
  them (section 6).
- **Deployment:** the app runs publicly in demo mode (recorded model answers, real execution), and can be
  switched to live mode with a real model.

## 2. Why this problem

General assistants such as Copilot or an enterprise chat model can *read* a policy and *say* whether a
system follows it. What they cannot do is prove it. A business-control question ("can a customer get more
refunded than they paid?") has a definite answer that only execution can give. A wrong answer is costly
either way: a missed loophole loses money, and a false alarm wastes an audit.

Loophole Hunter therefore treats the model as a hypothesis generator inside a harness that only
believes what it can run. That is the part that does not overlap with existing assistants, and it is
what makes the results measurable.

## 3. The synthetic company

**Voltaro Electronics Pvt Ltd** is an online electronics retailer in Delhi, generated from a fixed seed. It
has:

- **Documents:** Refund Policy v2 and v3, Procurement Policy v2, Change Management Policy, a support manual,
  procedures, meeting notes and a vendor contract, all with numbered clauses that can be cited.
- **Configuration:** the refund service, procurement and rule-engine settings that the company's code
  really reads.
- **Code and tests:** the refund and procurement services, a rule engine with templates, and the company's
  own test suite.
- **History:** about 6,000 orders, 1,060 refunds and 830 purchase orders, with payments, chargebacks,
  approvals, delegations and API logs.

Seeded on purpose:

| ID | Defect | Rule it breaks |
|---|---|---|
| L1 | No cumulative tracking per order: several refunds, each allowed, add up past the limit or the amount paid | INV-R1, INV-R2 |
| L2 | Duplicate-request protection is switched off | INV-R4 |
| L3 | Open chargebacks are not checked | INV-R3 |
| L4 | One global limit with no notion of which policy version covers an order (appears only after the limit is raised) | INV-R2 |
| L5 | The limit check drops the paise, so ₹5,000.99 passes a ₹5,000 limit | INV-R2 |
| P1 | Split purchase orders avoid the second approval | INV-P1 |
| P2 | The same invoice number in a different format is paid twice | INV-P4 |
| P3 | A delegate can approve their own purchase order | INV-P2 |

Also seeded:

- **Inconsistencies:** the configuration still says ₹5,000 although Refund Policy v3 says ₹10,000 (a
  meeting assigned the update and it was never made). The support manual disagrees with the policy.
- **Prompt injections:** two documents contain hidden text addressed to AI readers.
- **Traps:** for example, a pending duplicate of a failed refund.

The answer key ([WORLD_SPEC.md](WORLD_SPEC.md), v1.4) was machine-checked by an independent checker
(221/221 checks). The agents never see it, the world generator or the ground truth, and none of these is
in the deployed image.

## 4. Architecture

```
request ──► planner ──► [person signs off the business rules to test]
                              │
                              ▼
                 attacker ◄──► sandbox + oracle        (only executed violations count)
                              │
                              ▼
                 defender ◄──► six gates               (only fixes that pass every gate)
                              │
                              ▼
                 approval package (built by code, fingerprinted)
                              │
                              ▼
           [person approves / rejects / asks for a modification]
                              │
                              ▼
            execute with a single-use signed token ──► verify ──► audit log
```

| Part | What it does | Where the model is (and is not) trusted |
|---|---|---|
| Planner | Turns the request into one of nine intents, with a domain, a subject and a proposed change | Code checks that a named setting exists and that the value has the right type. Anything unclear becomes a question back to the user, and anything outside the company's material is declined |
| Attacker | Proposes attack scenarios (≤ 8 steps from nine fixed actions) and may ask read-only SQL questions | A scenario counts only if the **oracle**, which checks the business rules directly on the database, reports a new violation. The model's own claims play no part |
| Defender | Proposes a fix using only three change operations and the rule-engine templates the company already has | It sees the exact failed gate and tries again; after a few attempts it reports "no safe patch found" |
| Gates | (1) the fix applies cleanly; (2) every known exploit is blocked; (3) the company's own tests pass (tests that hard-code the old value are classified STALE by a fixed rule); (4) 200 random attacks fail; (5) the legitimate suites still work (300 refund and 100 purchasing cases); (6) replay of the whole history, where every decision that flips is judged by the oracle | Pure code |
| Knowledge | Documents split into citable clauses, with an injection quarantine; hybrid search (exact references + BM25 + optional embeddings, fused by rank); a knowledge graph built from the service catalog, glossary, front matter, YAML references and the Python syntax tree | No model writes graph edges. Impact analysis walks the graph and keeps the path as its explanation |
| Evidence ledger | Claims carry citations (document quote, file line, config value, SQL query, sandbox run, graph edge) | A verifier re-reads the source; a model cannot mark a claim true |
| Tools | A fixed registry, each tool with a risk class: READ, COMPUTE, SANDBOX_WRITE allowed; PROD_WRITE only with a valid token; PAYMENT never | Authorisation is code, not prompt text |
| Approvals | HMAC-SHA256 tokens naming the package, the fingerprint of its exact changes, the approver and the role; they expire and are single-use. Who may approve what follows the Change Management Policy | One changed character invalidates the token |
| Audit | Append-only, hash-chained log; `verify` finds any edit or deletion | |
| Workflow | The whole state is saved after every step; a crash or restart continues where it stopped | |
| LLM client | One interface for OpenAI-compatible servers, Anthropic and a mock. It handles rate limits, retry-after, overload backoff, outage vs daily-limit errors, record/replay, a cache that only asks new questions, and a token budget | Structured output is validated by pydantic, with a repair loop that shows the model its own errors |

Deployment: a FastAPI service (single background worker, API key) and a Streamlit web app. Both run in one
Docker image (two-stage build; ~900 MB, ~115 MB RAM) on Render's free tier.

## 5. How the Project 12 requirements are met

| Requirement | Implementation |
|---|---|
| Interpret a business request | Planner with nine intents; code-checked plans; clarification (SC-13) and abstention (SC-14) |
| Multi-step reasoning | Attacker rounds with execution feedback; defender retries driven by gate results; the workflow chains plan → sign-off → attack → defend → package → approval → execute → verify |
| Enterprise knowledge (RAG) | Hybrid search over clause-level passages; knowledge graph for dependencies and impact; evidence ledger for citations |
| Tool / API calls | Typed tool registry with risk classes; sandboxed company services; read-only SQL with a time limit and an authoriser that denies writes |
| Structured output | Every model answer is a pydantic schema (plans, attack rounds, patches, clause mappings) with validation and repair |
| Human in the loop | Two pauses: rule sign-off, and approve / reject / modify the package. Tokens are bound to the exact change, and approvers are checked against the change-management policy |
| Hallucination checks | Oracle-judged execution; evidence verifiers; gates; injection quarantine; code-checked plans. Exploit precision is measured |
| Evaluation metrics | 17 scenarios with a ground truth; loophole recall, exploit precision, patch success, legitimate-blocked, impact precision/recall, conflict detection, clause accuracy, unsafe executions, executions without approval, latency, tokens, cost |
| Failure handling | Resumable state; provider outages retried with replay of paid answers; daily-limit stop and resume; repair loops; PARTIAL / FAILED / NO_SAFE_PATCH_FOUND reported honestly; a crash inside a gate fails only that gate |
| Production deployment | Docker image, Render blueprint, API key, password-protected live mode, JSON logs with secret masking, hash-chained audit, health checks |

## 6. Evaluation

### 6.1 Method

- **Scenarios:** 17 scenarios cover every request type: red-team a change (SC-01), audits (SC-02, SC-08),
  confirm or refute a report (SC-03, SC-03b), evaluate a human fix (SC-04), conformance (SC-05),
  investigation (SC-06), history scan (SC-07), change-triggered retest (SC-09), rule sign-off (SC-10),
  approval decisions (SC-11a/b/c), ambiguity (SC-13), insufficient evidence (SC-14) and protected actions
  (SC-15).
- **Scripted people:** each scenario scripts the human decisions the workflow pauses for.
- **Grading:** a grader checks the outcome against the ground truth. It re-executes every reported exploit
  before believing it.

The harness was validated with a **reference agent**, which gives the answer-key responses through the same
interfaces. It passes **17/17** with every metric at 1.0, re-checked with the final code (`runs/eval/reference-final`). A failure in a model run is therefore the model's or the provider's, not the harness's.

Models (free tiers only):

| Model | Provider | Free-tier limits that mattered |
|---|---|---|
| openai/gpt-oss-120b | Groq | 8K tokens/min, ~200K tokens/day (rolling 24 h) |
| openai/gpt-oss-20b | Groq | the same, separately |
| gemma-4-31b-it | Google AI Studio | 16K tokens/min; frequent "high demand" (503) |
| gemini-4-hydrogen | Google AI Studio | 20 requests/day |

### 6.2 Results

[RESULTS TABLE]

### 6.3 Experiments

**E1: one-shot baseline vs the full system** (SC-01, SC-02, SC-08).

The baseline is a single model call. It gets the same brief the attacker gets (policies, configuration,
business rules, data layout) and must answer in the same scenario schema, but has no execution feedback, no gates
and no retries. Its scenarios are then executed and graded exactly like the agent's.

| Model | Setup | Attacks proposed | Exploit precision | Loophole recall SC-01 / SC-02 / SC-08 |
|---|---|---|---|---|
| gpt-oss-120b | one-shot | 9 | 0.33 (3 of 9 real) | 0.2 / 0.5 / 0.0 |
| gpt-oss-120b | full system | (see 6.2) | **1.0** | 0.6 / 0.75 / not run |
| gpt-oss-20b | one-shot | 24 (+ 1 invalid answer) | **0.0** (none real) | 0.0 / invalid output / 0.0 |
| gpt-oss-20b | full system | (see 6.2) | **1.0** | 0.0 / 0.5 / 0.0 |

The main finding is precision. Asked once, the models mostly propose abuse that does not work: 6 of 9
attacks for 120b and all 24 for 20b. The full system reports only what it reproduced, so its hallucinated
exploit rate is zero for both models. Recall is similar on SC-02, and the loop does better on SC-01. The
baseline's raw outputs are kept in `runs/eval/e1-*`.

**E3: model attacker vs random attacker.** A random attacker with the same budget (20 scenarios of ≤ 8
steps from the same nine actions, amounts biased to the boundaries) reaches a mean recall of **0.733** on
SC-01 (seeds: 0.8, 0.6, 0.8). The model attackers are not clearly better at *finding* loopholes. On SC-01,
120b reached 0.6 in this run, and 0.78 on average over SC-01/02/03 in the 5 December runs. Their value is
in being directed: they test the reported weakness, explain it, and feed the defender. Recall is the weak
point to improve (section 7).

**Not run:** E2 (defender set-ups), E4 (graph vs RAG-only impact) and E5 (injection-guard ablation); see
section 7.

### 6.4 Failure analysis

Every failed run was classified by cause.

**The model's own capability** (the system behaved correctly and reported it):

[MODEL FAILURES]

**The provider** (free-tier limits and outages; not counted against the model):

- Groq's daily token limit stopped every long evaluation; runs resumed the next day by replaying paid
  answers.
- Google's "high demand" errors lasted 25+ minutes and cut short every Google run, even with backoff.
  Hydrogen also answered through tool calls instead of text, needed 7-minute timeouts, and its 20
  requests/day went on retries.

**Bugs in this system, found by the live runs and fixed** (each now has a test):

| Bug | Found by | Fix |
|---|---|---|
| A malformed amount in a model's rule (`max_total: "order_amount_paid_at_least"`) crashed the replay gate | gpt-oss-20b on SC-04 | Amounts are pre-checked in the first gate; any crash inside a gate fails only that gate |
| Groq's `tool_use_failed` (HTTP 400) when gpt-oss emitted a stray tool call | gpt-oss, live runs | Retried as a model failure, not an outage |
| SQL `'now'` meant the computer's clock, so recordings stopped replaying the next day and answers depended on the day of the run | Demo replay failing the morning after recording | `'now'` is the company clock: SQLite's date functions and CURRENT_* are overridden in the read-only query runner |
| The regression gate could not run in the Docker image (pytest missing), and a broken installation was blamed on the patch | First Docker test | pytest is a runtime dependency; a broken suite raises SuiteUnavailable and is never blamed on a patch |
| A second demo run started from the first visitor's approved change | Docker test, three runs in a row | Demo mode restores the original company at every new run |
| The replay cache mixed answers from different models | A unit test written for the multi-model comparison | Recordings are filtered by model before replay |
| A resumed evaluation re-paid scenarios recorded before the clock fix (~72K tokens in four minutes) | Watching quota during resume | `--token-budget`; resume only the scenarios not yet run |

### 6.5 What the experimentation changed

The live runs drove most of the design. The main lessons:

- **The defender was the bottleneck, not the attacker.** On 5 December the attacker already had 100%
  precision and 78% average recall on SC-01/02/03. Fixes rarely passed the gates. Four changes made them
  pass:
  - removing the database schema from the defender's brief;
  - generating the exact template parameters from the rule engine;
  - showing every earlier attempt, each applied to the original configuration;
  - showing only sandbox-recorded facts. Attacker titles were sometimes wrong and misled it.

  After this, SC-03 passed end to end with gpt-oss-120b, and SC-01 produced a perfect package (impact and
  conflicts 1.0).
- **Free-tier token limits shape the agent.** Groq reserves the output limit inside the per-minute budget,
  so large prompts returned HTTP 413 and long answers were cut off. These changes fixed it:
  - low reasoning effort;
  - a 2,500-token output cap;
  - a compact attacker history (4,000 characters);
  - repairs that resend only the latest bad answer.
- **Record, replay and cache made iteration affordable.** One agent can be changed and re-run while the
  rest of the run replays for free. The same mechanism makes the public demo possible without a key.
- **Determinism is a feature.** Fixed seeds and a fixed company clock make runs reproducible. That is what
  allows resuming after an outage and checking any recorded run again.

## 7. Limitations and what was cut

- **One run per scenario.** The planned 3 repeats per experiment were cut to fit the deadline and the
  free-tier quotas. Earlier runs showed large run-to-run differences, so differences of one scenario
  between models are not meaningful.
- **Experiments E2, E4 and E5 were not run:** defender set-ups, graph vs RAG-only impact, and the
  injection-guard ablation. Their machinery exists; the quota did not.
- **Five live runs predate the clock fix:** gpt-oss-120b SC-02/03/04 and gpt-oss-20b SC-01/08. Their
  results were scored at the time and stand, but they cannot be replayed. The 20b runs were re-run under
  the fixed clock; the 120b ones were not, for lack of quota.
- **Incomplete model coverage.** Not every model ran all 17 scenarios before the deadline (section 6.2
  shows exactly which).
- **Groq vs Google is inconclusive on quality.** The Google runs could not be completed on the free tier.
  The deployed model is gpt-oss-120b because it completed real scenarios reliably.
- **Changes the system can model.** It can simulate changes to settings the company's systems read, and to
  the rule files. A change that exists only as policy wording cannot be simulated, so the planner asks
  back or declines instead of guessing.
- **A synthetic company.** It is realistic in structure (versioned policies, drift between documents and
  configuration, delegations, history), but small. A real deployment would need connectors to real
  systems and a sandbox the real services can run in.
- **Free tiers.** About 3–4 heavy requests a day per model. The live site is password-protected so the
  quota cannot be spent by strangers.

## 8. Running and reproducing

See the [README](../README.md). The two commands that reproduce section 6 are
`python tools/run_eval.py` (the reference agent) and
`python tools/run_eval.py --agent llm --env-file <model settings> --out <folder>`.
Recorded answers for the scored runs are kept under `runs/eval/<model>/answers/` so any run can be
replayed and checked.
