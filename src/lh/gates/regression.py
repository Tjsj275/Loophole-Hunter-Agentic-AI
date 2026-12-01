"""Gate 3: Voltaro's own tests, run against the candidate configuration.

A test that newly fails is either a REGRESSION (the change broke something) or STALE (the test
itself hard-codes the old value and must be updated). Which one is decided by a fixed rule
(WORLD_SPEC §17), never by an LLM's opinion.
"""

import ast
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

from lh.core.settings import get_settings
from lh.sandbox.changes import Change, SetConfig


def run_enterprise_suite(config_dir: Path, repo_dir: Path | None = None) -> dict[str, bool]:
    """Run Voltaro's tests in their own process; return {"tests/file.py::name": passed}."""
    repo = Path(repo_dir or get_settings().world_dir / "enterprise_repo")
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "report.xml"
        command = [
            sys.executable, "-m", "pytest", "-c", str(repo / "pytest.ini"), "--rootdir", str(repo),
            "-p", "no:cacheprovider", f"--junitxml={report}", str(repo / "tests"),
        ]  # fmt: skip
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        env["VOLTARO_CONFIG_DIR"] = str(config_dir)
        done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=300)
        if not report.exists():
            raise RuntimeError(f"Voltaro's tests could not run:\n{done.stdout[-2000:]}{done.stderr[-2000:]}")
        results = {}
        for case in ET.parse(report).getroot().iter("testcase"):
            file = case.get("classname", "").split(".")[-1]
            name = f"tests/{file}.py::{case.get('name')}"
            results[name] = case.find("failure") is None and case.find("error") is None
        return results


def test_source(test_id: str, repo_dir: Path | None = None) -> str:
    """The source code of one test function, e.g. "tests/test_x.py::test_y"."""
    repo = Path(repo_dir or get_settings().world_dir / "enterprise_repo")
    file, name = test_id.split("::")
    text = (repo / file).read_text(encoding="utf-8")
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef) and node.name == name.split("[")[0]:
            return ast.get_source_segment(text, node)
    raise LookupError(f"{test_id} not found")


def is_stale(test_id: str, changes: Iterable[Change], repo_dir: Path | None = None) -> bool:
    """True if the test is about a changed key AND hard-codes that key's old value (or ±1)."""
    source = test_source(test_id, repo_dir)
    numbers = _numbers(source)
    for change in changes:
        if isinstance(change, SetConfig) and type(change.old) is int and change.key in source:
            if numbers & {change.old - 1, change.old, change.old + 1}:
                return True
    return False


def _numbers(source: str) -> set[float]:
    """Every number written in the code, including numbers inside strings such as "5001.00"."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            found.add(float(node.value))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                found.add(float(node.value))
            except ValueError:
                pass
    return found


test_source.__test__ = False  # its name starts with "test_", but it is not a pytest test
