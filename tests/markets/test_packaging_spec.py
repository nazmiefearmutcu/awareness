"""PyInstaller spec guards: the frozen sidecar must be able to import torch and transformers.

``torch.cuda`` must not be excluded: ``import torch`` imports it even on CPU-only builds, so an
exclude there disables FinBERT and the embedder in the installed app (silent fallbacks).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parents[2] / "packaging" / "awareness-markets.spec"

# Simulates PyInstaller's excludes: any import of an excluded module (or a submodule of it) fails
# the same way it does in the frozen build. Runs in a fresh interpreter so the test process
# never imports torch.
SCRIPT = """
import json
import sys

excludes = json.loads(sys.argv[1])


class _ExcludeFinder:
    @staticmethod
    def find_spec(name, path, target=None):
        for x in excludes:
            if name == x or name.startswith(x + "."):
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, _ExcludeFinder)

import torch  # noqa: E402
from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer  # noqa: E402,F401

print("ok", torch.__version__)
"""


def spec_excludes() -> list[str]:
    """Return the ``excludes=`` list of the ``Analysis(...)`` call, parsed without executing the spec."""
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Analysis":
            for kw in node.keywords:
                if kw.arg == "excludes":
                    return list(ast.literal_eval(kw.value))
    raise AssertionError(f"no Analysis(excludes=...) in {SPEC}")


def spec_data_packages() -> list[str]:
    """Return the package tuple of the first ``for pkg in (...)`` loop that calls ``collect_data_files``."""
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple)):
            continue
        if any(getattr(n.func, "id", None) == "collect_data_files" for n in ast.walk(node) if isinstance(n, ast.Call)):
            return list(ast.literal_eval(node.iter))
    raise AssertionError(f"no `for pkg in (...)` loop calling collect_data_files in {SPEC}")


def _stderr_tail(result: subprocess.CompletedProcess[str], lines: int = 15) -> str:
    return "\n".join(result.stderr.strip().splitlines()[-lines:])


def _run_simulation(excludes: list[str]) -> subprocess.CompletedProcess[str]:
    # Fixed argv: this interpreter running the simulation script above; callers check the exit code.
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", SCRIPT, json.dumps(excludes)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _ml_stack_missing() -> bool:
    # Not a skip case for a user-site-only install: this parent process (no -I) sees the user site and
    # reports the stack as present, while the child runs with -I, ignores the user site, and fails to
    # import it, so the test FAILS rather than skipping.
    return importlib.util.find_spec("torch") is None or importlib.util.find_spec("transformers") is None


def test_spec_bundles_data_files_of_tld_and_courlan() -> None:
    # courlan reads tld's suffix list by path (tld/res/*.txt); without it the frozen app silently
    # loses domain extraction and logs a failed public-suffix fetch on every run.
    packages = spec_data_packages()
    assert "courlan" in packages, f"collect_data_files package list was not parsed: {packages}"
    assert "tld" in packages, "tld data files are not bundled; courlan's get_tld then fails in the frozen app"


def test_spec_does_not_exclude_torch_cuda() -> None:
    excludes = spec_excludes()
    assert "triton" in excludes, "spec excludes list was not parsed (triton missing)"
    # Sub-modules count too: excluding torch.cuda.amp breaks the same import chain.
    bad = [x for x in excludes if x == "torch.cuda" or x.startswith("torch.cuda.")]
    assert not bad, (
        "torch.cuda must not be excluded: `import torch` imports it even on CPU builds; "
        f"spec excludes {bad}"
    )


@pytest.mark.slow
def test_excluded_modules_do_not_break_torch_and_transformers() -> None:
    if _ml_stack_missing():
        pytest.skip("torch or transformers not installed")
    result = _run_simulation(spec_excludes())
    assert result.returncode == 0, "simulated excludes broke the import; stderr tail:\n" + _stderr_tail(result)
    assert result.stdout.startswith("ok "), f"unexpected stdout: {result.stdout!r}"


@pytest.mark.slow
def test_simulation_detects_a_breaking_exclude() -> None:
    if _ml_stack_missing():
        pytest.skip("torch or transformers not installed")
    result = _run_simulation([*spec_excludes(), "torch.cuda"])
    assert result.returncode != 0, "an exclude of torch.cuda should break the import but the run passed"
    assert "No module named 'torch.cuda'" in result.stderr, (
        "expected the exact torch.cuda import error; stderr tail:\n" + _stderr_tail(result)
    )
