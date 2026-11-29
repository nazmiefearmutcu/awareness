"""packaging/check_bundle.py: runtime data in site-packages that the frozen bundle lacks.

Runs against a fake site-packages and a fake dist under tmp_path, with ``--packages`` so neither a
PyInstaller build nor the runtime probe is needed. The candidate and filter helpers are tested directly.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path, PurePosixPath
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
    _write(root / "alpha" / "__init__.py")
    _write(root / "alpha" / "res" / "data.txt", "runtime data")  # runtime data: must be bundled
    _write(root / "alpha" / "x.h")  # build-time header: never reported
    _write(root / "alpha" / "py.typed")  # PEP 561 marker: never reported
    _write(root / "alpha" / "LICENSE.txt", "license")  # license file: never reported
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
    rc = check.main([str(dist), "--site-packages", str(site), "--packages", "alpha,beta,gamma"])
    out = capsys.readouterr().out.splitlines()
    assert rc == 1
    assert [line for line in out if line.startswith("alpha: ")] == ["alpha: res/data.txt"]
    assert [line for line in out if line.startswith("gamma: ")] == ["gamma: res/g.txt"]
    assert not any("x.h" in line or "dist-info" in line or "_native" in line or "py.typed" in line
                   or "LICENSE" in line for line in out)
    assert out[-1] == "bundle data check: 2 missing runtime files in 2 packages"


def test_only_the_listed_packages_are_checked(
    site: Path, dist: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script()
    rc = check.main([str(dist), "--site-packages", str(site), "--packages", "alpha"])
    out = capsys.readouterr().out.splitlines()
    assert rc == 1
    assert out == ["alpha: res/data.txt", "bundle data check: 1 missing runtime files in 1 packages"]


def test_passes_once_the_files_are_bundled(site: Path, dist: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _load_script()
    _write(dist / "_internal" / "alpha" / "res" / "data.txt", "runtime data")
    _write(dist / "_internal" / "gamma" / "res" / "g.txt", "runtime data")
    rc = check.main([str(dist), "--site-packages", str(site), "--packages", "alpha,beta,gamma"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "bundle data check: OK"


def test_ignore_patterns_accept_known_gaps(site: Path, dist: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _load_script()
    rc = check.main([
        str(dist), "--site-packages", str(site), "--packages", "alpha,beta,gamma",
        "--ignore", "alpha/res/*", "--ignore", "gamma/*",
    ])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "bundle data check: OK"


def test_accepts_the_internal_folder_itself(site: Path, dist: Path, capsys: pytest.CaptureFixture[str]) -> None:
    check = _load_script()
    rc = check.main([str(dist / "_internal"), "--site-packages", str(site), "--packages", "alpha"])
    assert rc == 1
    assert "alpha: res/data.txt" in capsys.readouterr().out


def test_candidates_are_bundled_and_imported() -> None:
    check = _load_script()
    assert check.candidate_packages({"tld", "mypy", "courlan"}, {"tld", "courlan", "numpy"}) == {"tld", "courlan"}
    assert check.candidate_packages({"mypy"}, {"numpy"}) == set()


def test_missing_pyinstaller_returns_2_with_a_message(
    site: Path, dist: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script()

    def _no_pyinstaller() -> None:
        raise ImportError("No module named 'PyInstaller'")

    monkeypatch.setattr(check, "_carchive_reader", _no_pyinstaller)
    rc = check.main([str(dist), "--site-packages", str(site)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "PyInstaller is not importable" in err
    assert "--packages" in err


@pytest.mark.parametrize(
    ("rel", "runtime"),
    [
        ("res/data.txt", True),
        ("res/effective_tld_names.dat.txt", True),
        ("py.typed", False),
        ("LICENSE.txt", False),
        ("licence.md", False),
        ("NOTICE", False),
        ("pkg/COPYING", False),
        ("x.h", False),
    ],
)
def test_runtime_file_filter(rel: str, runtime: bool) -> None:
    check = _load_script()
    assert check._is_runtime_file(PurePosixPath(rel)) is runtime


def test_spec_data_packages_are_read_from_the_spec() -> None:
    check = _load_script()
    packages = check.spec_data_packages(check.SPEC_FILE)
    assert {"tld", "exchange_calendars", "tldextract", "transformers"} <= set(packages)
    assert "uvicorn" not in packages  # the hiddenimports loop calls collect_submodules, not collect_data_files


def test_spec_data_packages_join_the_runtime_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    check = _load_script()
    report = {"modules": ["awareness", "numpy"], "skipped": {}}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report) + "\n", stderr="")

    monkeypatch.setattr(check.subprocess, "run", fake_run)
    names = check.runtime_top_level_names(tmp_path, tmp_path, ["tld", "exchange_calendars"])
    assert names == {"awareness", "numpy", "tld", "exchange_calendars"}


def test_unimportable_probe_package_is_reported_and_still_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script()
    report = {"modules": ["awareness"], "skipped": {"tld": "ModuleNotFoundError: No module named 'tld'"}}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    monkeypatch.setattr(check.subprocess, "run", fake_run)
    names = check.runtime_top_level_names(tmp_path, tmp_path, ["tld"])
    assert "tld" in names
    assert "could not import tld" in capsys.readouterr().err


def test_probe_timeout_returns_2_with_a_message(
    site: Path, dist: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script()
    _write(dist / "awareness-markets.exe")

    def hung(cmd: list[str], **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(check, "_carchive_reader", lambda: object)
    monkeypatch.setattr(check, "bundled_top_level_names", lambda internal, exe, reader: {"alpha"})
    monkeypatch.setattr(check.subprocess, "run", hung)
    rc = check.main([str(dist), "--site-packages", str(site)])
    assert rc == 2
    assert "timed out" in capsys.readouterr().err


def test_namespace_package_without_init_is_checked(
    site: Path, dist: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _load_script()
    _write(site / "ns" / "res" / "n.txt", "runtime data")  # no __init__.py: a namespace package
    _write(dist / "_internal" / "ns" / "placeholder.txt")
    assert check._find_site_package("ns", [site]) == site / "ns"
    rc = check.main([str(dist), "--site-packages", str(site), "--packages", "ns"])
    assert rc == 1
    assert "ns: res/n.txt" in capsys.readouterr().out
