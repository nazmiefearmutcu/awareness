"""packaging/check_bundle.py: runtime data in site-packages that the frozen bundle lacks.

Runs against a fake site-packages and a fake dist under tmp_path, so no PyInstaller build is needed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "packaging" / "check_bundle.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_bundle", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def site(tmp_path: Path) -> Path:
    root = tmp_path / "site-packages"
    _write(root / "alpha" / "__init__.py", "import gamma\n")  # gamma: imported, has no folder in the bundle
    _write(root / "alpha" / "res" / "data.txt", "runtime data")  # runtime data: must be bundled
    _write(root / "alpha" / "x.h")  # build-time header: never reported
    _write(root / "beta" / "__init__.py")
    _write(root / "beta" / "_native.pyd")  # native library: relocated by PyInstaller below
    _write(root / "gamma" / "__init__.py")
    _write(root / "gamma" / "res" / "g.txt", "runtime data")
    _write(root / "alpha-1.0.dist-info" / "RECORD")  # metadata at site root: never reported
    return root


@pytest.fixture()
def dist(tmp_path: Path) -> Path:
    root = tmp_path / "dist" / "awareness-markets"
    internal = root / "_internal"
    _write(internal / "alpha" / "__init__.py")  # alpha/res/data.txt deliberately missing
    _write(internal / "beta" / "__init__.py")
    _write(internal / "_native.pyd")  # beta's native library relocated to the top of _internal
    return root


def test_reports_only_the_missing_runtime_files(
    site: Path, dist: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script()
    rc = check.main([str(dist), "--site-packages", str(site)])
    out = capsys.readouterr().out.splitlines()
    assert rc == 1
    assert [line for line in out if line.startswith("alpha: ")] == ["alpha: res/data.txt"]
    # gamma has no folder in the bundle, but alpha imports it, so its data is checked too.
    assert [line for line in out if line.startswith("gamma: ")] == ["gamma: res/g.txt"]
    assert not any("x.h" in line or "dist-info" in line or "_native" in line for line in out)
    assert out[-1] == "bundle data check: 2 missing runtime files in 2 packages"


def test_passes_once_the_files_are_bundled(site: Path, dist: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _load_script()
    _write(dist / "_internal" / "alpha" / "res" / "data.txt", "runtime data")
    _write(dist / "_internal" / "gamma" / "res" / "g.txt", "runtime data")
    rc = check.main([str(dist), "--site-packages", str(site)])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "bundle data check: OK"


def test_ignore_patterns_accept_known_gaps(site: Path, dist: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _load_script()
    rc = check.main([str(dist), "--site-packages", str(site), "--ignore", "alpha/res/*", "--ignore", "gamma/*"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "bundle data check: OK"


def test_accepts_the_internal_folder_itself(site: Path, dist: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _load_script()
    rc = check.main([str(dist / "_internal"), "--site-packages", str(site)])
    assert rc == 1
    assert "alpha: res/data.txt" in capsys.readouterr().out
