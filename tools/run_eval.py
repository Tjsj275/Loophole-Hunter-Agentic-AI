"""Run the evaluation: python tools/run_eval.py [--agent reference|llm] [--scenarios ...] [--repeats 3]

    --agent reference   the perfect agent from the answer key (checks the harness; costs nothing)
    --agent llm         the model configured in .env (LH_LLM_PROVIDER, LH_LLM_MODEL, ...)

Results go to eval/results/<time>/: results.json (everything) and summary.md (the table).
"""

import argparse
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
from lh.llm.client import make_llm


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent", choices=["reference", "llm"], default="reference")
    parser.add_argument("--scenarios", help="comma-separated ids, default: all")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--fuzz", type=int, default=200, help="random attacks per gate run")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, help="model settings to use instead of .env")
    args = parser.parse_args(argv)
    if args.env_file:
        use_env_file(args.env_file)

    db_path = get_settings().enterprise_db
    if args.agent == "reference":
        orders = yaml.safe_load((gt.GROUND_TRUTH / "labels.yaml").read_text(encoding="utf-8"))["orders"]

        def agent(scenario):
            with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
                return reference_llm(scenario, conn, orders)
    else:

        def agent(scenario):
            return make_llm()

    scenarios = load_scenarios(args.scenarios.split(",") if args.scenarios else None)
    who = get_settings().llm_model if args.agent == "llm" else "reference"
    print(f"running {len(scenarios)} scenarios x {args.repeats} with {who} ...", flush=True)
    outcomes = run_all(scenarios, agent, db_path, args.repeats, args.fuzz)
    model = get_settings().llm_model if args.agent == "llm" else "reference (answer key)"
    extra = {"model": model, "E3_random_attacker": random_attacker_recall(db_path)}
    folder = args.out or PROJECT_ROOT / "eval" / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    report = write_report(outcomes, extra, folder)
    for key, value in summary(outcomes).items():
        print(f"{key:>30}: {value}")
    print(f"\nfull report: {report}")
    return 0 if all(o.passed for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
