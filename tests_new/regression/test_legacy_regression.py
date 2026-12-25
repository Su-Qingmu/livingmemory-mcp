"""Legacy Regression driver (W3) - invoke and compare only.

This module RUNS the upstream plugin suite in the AstrBot CI layout and
COMPARES the result against the frozen M0.1 baseline.  It never modifies
upstream tests/**, the root pytest.ini or any plugin file.

M0.1 frozen baseline (docs/standalone/testing-baseline.md §10.2):
* full suite: 1 failed (Node asset case only) / 1762 passed / 2 deselected;
* collect-only: 1763 collected + 2 deselected (1765 items total).

Opt-in gates (all must hold, otherwise the tests SKIP with the reason):
* LM_RUN_LEGACY_REGRESSION=1 (explicit opt-in - the full run takes ~4 min);
* the AstrBot layout exists (env LM_ASTRBOT_ROOT or the reference/ default);
* the AstrBot venv interpreter exists (env LM_ASTRBOT_PYTHON or the
  .venvs/lm-astrbot default).

Note: running pytest/coverage inside the layout writes untracked artefacts
(.pytest_cache, .coverage).  The coverage data file is redirected out of the
layout via COVERAGE_FILE so the plugin tree stays untouched.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.regression

# frozen M0.1 baseline
BASELINE_COLLECTED = 1763
BASELINE_DESELECTED = 2
BASELINE_PASSED = 1762
BASELINE_FAILED = 1
EXPECTED_ONLY_FAILURE = (
    "tests/test_dashboard_assets.py::test_dashboard_build_outputs_are_current"
)

_REPO_ROOT = Path(__file__).resolve().parents[2]  # .../wt-w3-testing
_DEFAULT_LAYOUT = (
    _REPO_ROOT.parent
    / "reference"
    / "AstrBot"
    / "data"
    / "plugins"
    / "astrbot_plugin_livingmemory"
)
_DEFAULT_PYTHON = _REPO_ROOT.parent / ".venvs" / "lm-astrbot" / "Scripts" / "python.exe"


def _layout() -> Path:
    return Path(os.environ.get("LM_ASTRBOT_ROOT", str(_DEFAULT_LAYOUT)))


def _interpreter() -> Path:
    return Path(os.environ.get("LM_ASTRBOT_PYTHON", str(_DEFAULT_PYTHON)))


def _gates_or_skip(*, need_opt_in: bool):
    if need_opt_in and os.environ.get("LM_RUN_LEGACY_REGRESSION") != "1":
        pytest.skip(
            "opt-in only: set LM_RUN_LEGACY_REGRESSION=1 to run the upstream suite "
            "(~4 min); collection-only evidence stays on the baseline numbers",
        )
    layout = _layout()
    if not (layout / "pytest.ini").is_file():
        pytest.skip(
            f"AstrBot CI layout not found: {layout} (trigger condition for the legacy regression run)"
        )
    py = _interpreter()
    if not py.is_file():
        pytest.skip(
            f"AstrBot venv interpreter not found: {py} (trigger condition for the legacy regression run)"
        )
    return layout, py


def _run(py: Path, layout: Path, args: list, *, timeout_s: int = 1800) -> str:
    env = dict(os.environ)
    # keep the upstream plugin tree clean: coverage data goes to the worktree
    env["COVERAGE_FILE"] = str(_REPO_ROOT / ".coverage-w3-legacy")
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [str(py), "-m", *args],
        cwd=str(layout),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout_s,
    )
    return proc.stdout + proc.stderr


def _parse_summary(output: str) -> dict:
    """Parse the pytest terminal summary line (e.g. '1 failed, 1762 passed, 2 deselected')."""
    tail = output.strip().splitlines()[-1] if output.strip() else ""
    counts = {}
    for part in tail.replace("warnings", "").split(","):
        m = re.match(r"\s*(\d+)\s+(\w+)", part)
        if m:
            counts[m.group(2)] = int(m.group(1))
    return {"line": tail, "counts": counts}


def _parse_collect_summary(output: str) -> dict:
    """Parse the -q collect-only tail (e.g. '1763/1765 tests collected (2 deselected) in 5.59s')."""
    tail = output.strip().splitlines()[-1] if output.strip() else ""
    m = re.search(r"(\d+)/(\d+) tests collected \((\d+) deselected\)", tail)
    if not m:
        pytest.fail(f"could not parse collect-only summary from: {tail!r}")
    return {
        "collected": int(m.group(1)),
        "total": int(m.group(2)),
        "deselected": int(m.group(3)),
        "line": tail,
    }


def test_legacy_collect_only_matches_m01_baseline():
    """Collect-surface evidence: 1763 collected + 2 deselected, no extra items."""
    layout, py = _gates_or_skip(need_opt_in=False)
    output = _run(py, layout, ["pytest", "--collect-only", "-q"], timeout_s=300)
    parsed = _parse_collect_summary(output)
    assert parsed["collected"] == BASELINE_COLLECTED, (
        parsed["line"],
        BASELINE_COLLECTED,
    )
    assert parsed["deselected"] == BASELINE_DESELECTED, parsed["line"]


def test_legacy_full_suite_matches_m01_baseline():
    """Full regression: 1 failed (Node asset) / 1762 passed / 2 deselected."""
    layout, py = _gates_or_skip(need_opt_in=True)
    output = _run(py, layout, ["coverage", "run", "-m", "pytest", "-q"], timeout_s=1800)
    parsed = _parse_summary(output)
    counts = parsed["counts"]
    assert counts.get("passed") == BASELINE_PASSED, (parsed["line"], BASELINE_PASSED)
    assert counts.get("failed") == BASELINE_FAILED, (parsed["line"], BASELINE_FAILED)
    assert counts.get("deselected") == BASELINE_DESELECTED, parsed["line"]
    failures = re.findall(r"FAILED (\S+)", output)
    assert failures == [EXPECTED_ONLY_FAILURE], failures
