"""Run the evaluation: python tools/run_eval.py [--agent reference|llm] [--scenarios ...] [--repeats 3]

    --agent reference   the perfect agent from the answer key (checks the harness; costs nothing)
    --agent llm         the model configured in .env (LH_LLM_PROVIDER, LH_LLM_MODEL, ...)

Results go to eval/results/<time>/ (or --out): results.json (everything) and summary.md (the table).
With the llm agent every run also keeps its model's answers in <out>/answers/. A run the provider
cuts off (overload, timeout) is tried again, replaying what was already answered; if the daily
limit runs out, the same command with the same --out continues later where it stopped.
"""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import yaml
from evalkit import ground_truth as gt
from evalkit.harness import load_scenarios, random_attacker_recall, run_all, summary, write_report
from evalkit.reference_agent import reference_llm

from lh.core.settings import PROJECT_ROOT, get_settings, use_env_file
from lh.llm.client import BudgetLLM, TokenBudget, make_llm


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent", choices=["reference", "llm"], default="reference")
    parser.add_argument("--scenarios", help="comma-separated ids, default: all")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--fuzz", type=int, default=200, help="random attacks per gate run")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, help="model settings to use instead of .env")
    parser.add_argument("--outage-retries", type=int, default=3, help="tries after a provider outage")
    parser.add_argument("--experiment", choices=["E1"], help="E1: one-shot baseline on SC-01, SC-02, SC-08")
    parser.add_argument("--token-budget", type=int,
                        help="stop after spending this many tokens (keeps the rest of the daily allowance "
                        "for other work); the same command continues later")  # fmt: skip
    args = parser.parse_args(argv)
    if args.env_file:
        use_env_file(args.env_file)

    db_path = get_settings().enterprise_db
    if args.experiment == "E1":
        return _e1(args, db_path)
    if args.agent == "reference":
        orders = yaml.safe_load((gt.GROUND_TRUTH / "labels.yaml").read_text(encoding="utf-8"))["orders"]

        def agent(scenario):
            with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
                return reference_llm(scenario, conn, orders)
    else:
        budget = TokenBudget(args.token_budget) if args.token_budget else None

        def agent(scenario):
            return BudgetLLM(make_llm(), budget) if budget else make_llm()

    scenarios = load_scenarios(args.scenarios.split(",") if args.scenarios else None)
    folder = args.out or PROJECT_ROOT / "eval" / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    live = args.agent == "llm"
    who = get_settings().llm_model if live else "reference"
    print(f"running {len(scenarios)} scenarios x {args.repeats} with {who} into {folder} ...", flush=True)
    outcomes = run_all(scenarios, agent, db_path, args.repeats, args.fuzz,
                       answers=folder / "answers" if live else None,
                       outage_retries=args.outage_retries if live else 0)  # fmt: skip
    model = get_settings().llm_model if live else "reference (answer key)"
    extra = {"model": model, "E3_random_attacker": random_attacker_recall(db_path)}
    report = write_report(outcomes, extra, folder)
    for key, value in summary(outcomes).items():
        print(f"{key:>30}: {value}")
    print(f"\nfull report: {report}")
    if outcomes and outcomes[-1].quota_exhausted:
        print(f"STOPPED at {outcomes[-1].id}: daily limit or token budget used up. "
              "Run the same command (same --out) later.")  # fmt: skip
    return 0 if all(o.passed for o in outcomes) else 1


def _e1(args, db_path) -> int:
    from evalkit.one_shot import one_shot_baseline

    model = get_settings().llm_model
    print(f"experiment E1: one-shot baseline with {model} ...", flush=True)
    results = {"model": model, "E1_one_shot": one_shot_baseline(make_llm(), db_path)}
    folder = args.out or PROJECT_ROOT / "eval" / "results" / datetime.now().strftime("e1-%Y%m%d-%H%M%S")
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps(results, indent=2, ensure_ascii=False)
    (folder / "e1.json").write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
