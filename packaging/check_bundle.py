"""Bundle data check: runtime data the frozen sidecar needs but its spec did not bundle.

PyInstaller only bundles what its import tracing sees. Package data that a library reads by path at
runtime (for example ``tld/res/*.txt``) is silently absent when the spec does not list the package, and
the frozen app then degrades without an error. This script lists such gaps after every build.

Candidates are the packages that are both bundled (top-level names in the exe's PYZ archive plus the
folders in ``_internal``) and imported by the service at runtime (a probe subprocess). Only those are
compared with their site-packages folder, so build-time or merely traced packages are not reported.

Run it with the build venv's Python (PyInstaller reads the exe archive):
``.venv\\Scripts\\python.exe packaging\\check_bundle.py dist\\awareness-markets``.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
import sysconfig
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

# Build-time or non-runtime files: a missing one is not a runtime gap.
NON_RUNTIME_SUFFIXES = {
    ".py", ".pyc", ".pyi", ".pyx", ".pxd", ".pxi", ".h", ".hpp", ".cuh", ".c", ".cpp",
    ".lib", ".a", ".exp", ".def", ".exe", ".md", ".rst",
}
NON_RUNTIME_PARTS = {"__pycache__", "tests", "test", "testing", "docs", "examples", "include"}
NON_RUNTIME_DIR_SUFFIXES = (".dist-info", ".egg-info")
NON_RUNTIME_NAMES = ("py.typed",)  # PEP 561 marker, exact name
NON_RUNTIME_NAME_PREFIXES = ("license", "licence", "copying", "notice", "authors")  # case-insensitive
# PyInstaller relocates native libraries into _internal, so these are checked by file name instead.
NATIVE_SUFFIXES = {".pyd", ".dll", ".so"}

REPO_ROOT = Path(__file__).resolve().parent.parent
IGNORE_FILE = Path(__file__).resolve().parent / "bundle_ignore.txt"

# Modules the service loads lazily or at import time. Importing them (no network, no model load) shows
# which packages the service really uses; NewsPipeline.build imports the news/nlp/ml ones on first use.
PROBE_MODULES = (
    "awareness.markets.news.pipeline", "awareness.markets.news.extract", "awareness.markets.news.enrich",
    "awareness.markets.news.gnews_decode", "awareness.markets.news.cluster", "awareness.markets.news.quality",
    "awareness.markets.news.relevance", "awareness.markets.news.origin",
    "awareness.markets.nlp.entities", "awareness.markets.nlp.sentiment", "awareness.markets.nlp.taxonomy",
    "awareness.markets.ml.embed", "awareness.markets.ml.heads",
)
PROBE_CODE = """
import importlib, importlib.util, json, sys
sys.path.insert(0, sys.argv[1])
import awareness.markets.app  # noqa: F401
from awareness.markets import scheduler
scheduler.default_collectors()  # imports every collector module
for name in sys.argv[2].split(","):
    if importlib.util.find_spec(name) is not None:
        importlib.import_module(name)
import torch  # noqa: F401
from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer  # noqa: F401
print(json.dumps(sorted({m.split(".")[0] for m in sys.modules})))
"""


class ProbeError(RuntimeError):
    """The runtime import probe failed; the message carries the stderr tail."""


def _internal_dir(dist: Path) -> Path:
    return dist if dist.name == "_internal" else dist / "_internal"


def _default_site_dirs() -> list[Path]:
    paths = sysconfig.get_paths()
    dirs = [Path(paths["purelib"]), Path(paths["platlib"])]
    return list(dict.fromkeys(dirs))  # purelib and platlib are often the same folder


def _carchive_reader() -> Any:
    """Import PyInstaller's archive reader; a separate function so tests can make it fail."""
    from PyInstaller.archive.readers import CArchiveReader  # noqa: PLC0415  (build venv only)

    return CArchiveReader


def bundled_top_level_names(internal: Path, exe: Path, reader_cls: Any) -> set[str]:
    """Top-level package names in the exe's PYZ archive, plus the folders in ``_internal``."""
    names: set[str] = set()
    car = reader_cls(str(exe))
    for entry_name, entry in car.toc.items():
        if entry[-1] == "z":  # PYZ archive of pure-Python modules
            names.update(mod.split(".")[0] for mod in car.open_embedded_archive(entry_name).toc)
    names.update(p.name for p in internal.iterdir() if p.is_dir())
    return names


def runtime_top_level_names(src: Path, root: Path) -> set[str]:
    """Top-level module names the service imports at runtime, found by a probe subprocess.

    ``-I`` ignores PYTHONPATH, so the repo's ``src`` is passed as an argument and put on sys.path.
    """
    proc = subprocess.run(
        [sys.executable, "-I", "-c", PROBE_CODE, str(src), ",".join(PROBE_MODULES)],
        cwd=root, capture_output=True, text=True, timeout=900,
    )
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-15:])
        raise ProbeError(f"runtime import probe failed (exit {proc.returncode}):\n{tail}")
    return set(json.loads(proc.stdout.strip().splitlines()[-1]))


def candidate_packages(bundled: Iterable[str], runtime: Iterable[str]) -> set[str]:
    """Packages that are both bundled and imported at runtime: the only ones whose data matters."""
    return set(bundled) & set(runtime)


def _read_ignore_file(path: Path) -> list[str]:
    if not path.is_file():
        return []
    patterns = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            patterns.append(line)
    return patterns


def _is_runtime_file(rel: PurePosixPath) -> bool:
    if rel.suffix in NON_RUNTIME_SUFFIXES:
        return False
    if any(part in NON_RUNTIME_PARTS or part.endswith(NON_RUNTIME_DIR_SUFFIXES) for part in rel.parts):
        return False
    name = rel.name.lower()
    if name in NON_RUNTIME_NAMES or name.startswith(NON_RUNTIME_NAME_PREFIXES):
        return False
    return True


def _find_site_package(pkg: str, site_dirs: list[Path]) -> Path | None:
    for site in site_dirs:
        if (site / pkg / "__init__.py").is_file():
            return site / pkg
    return None


def find_missing(
    internal: Path, site_dirs: list[Path], candidates: Iterable[str], ignore: list[str]
) -> dict[str, list[str]]:
    """Return ``{package: [relative paths]}`` of runtime files in site-packages that the bundle lacks."""
    names_in_bundle: set[str] | None = None  # built lazily: only needed when a native library is missing
    missing: dict[str, list[str]] = {}
    for pkg in sorted(candidates):
        bundled = internal / pkg
        site_pkg = _find_site_package(pkg, site_dirs)
        if site_pkg is None:
            continue
        for src in sorted(site_pkg.rglob("*")):
            if not src.is_file():
                continue
            rel = PurePosixPath(src.relative_to(site_pkg).as_posix())
            if any(fnmatch.fnmatch(f"{pkg}/{rel}", pat) for pat in ignore):
                continue
            if (bundled / rel.as_posix()).is_file():
                continue
            if rel.suffix in NATIVE_SUFFIXES:
                if names_in_bundle is None:
                    names_in_bundle = {p.name for p in internal.rglob("*") if p.is_file()}
                if src.name in names_in_bundle:
                    continue  # relocated by PyInstaller
            elif not _is_runtime_file(rel):
                continue
            missing.setdefault(pkg, []).append(rel.as_posix())
    return missing


def _find_exe(dist: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    exes = sorted(dist.glob("*.exe"))
    if len(exes) != 1:
        raise FileNotFoundError(f"expected one *.exe in {dist}, found {len(exes)}; pass --exe")
    return exes[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a PyInstaller bundle for runtime data missing from the spec.")
    parser.add_argument("dist", type=Path, help="the dist\\awareness-markets folder (or its _internal folder)")
    parser.add_argument("--exe", type=Path, help="the frozen exe (default: the single *.exe in the dist folder)")
    parser.add_argument(
        "--site-packages", action="append", type=Path, metavar="DIR",
        help="site-packages folder the bundle was built from (repeatable; default: this interpreter's)",
    )
    parser.add_argument(
        "--packages", metavar="A,B,C",
        help="check exactly these packages, skipping the exe and runtime-probe candidate detection",
    )
    parser.add_argument(
        "--ignore", action="append", default=[], metavar="PKG/GLOB",
        help="fnmatch pattern on 'pkg/relative/path' to accept (repeatable, in addition to bundle_ignore.txt)",
    )
    args = parser.parse_args(argv)

    internal = _internal_dir(args.dist)
    if not internal.is_dir():
        print(f"bundle data check: no _internal folder under {args.dist}", file=sys.stderr)
        return 2
    site_dirs = args.site_packages or _default_site_dirs()
    ignore = [*args.ignore, *_read_ignore_file(IGNORE_FILE)]

    if args.packages is not None:
        candidates = {p.strip() for p in args.packages.split(",") if p.strip()}
    else:
        try:
            reader_cls = _carchive_reader()
        except ImportError as exc:
            print(
                "bundle data check: PyInstaller is not importable, so the exe archive cannot be read "
                f"({exc}). Run with the build venv's Python, or pass --packages.",
                file=sys.stderr,
            )
            return 2
        try:
            exe = _find_exe(args.dist if args.dist.name != "_internal" else args.dist.parent, args.exe)
            bundled = bundled_top_level_names(internal, exe, reader_cls)
            runtime = runtime_top_level_names(REPO_ROOT / "src", REPO_ROOT)
        except (OSError, ProbeError, ValueError) as exc:
            print(f"bundle data check: {exc}", file=sys.stderr)
            return 2
        candidates = candidate_packages(bundled, runtime)

    missing = find_missing(internal, site_dirs, candidates, ignore)
    if not missing:
        print("bundle data check: OK")
        return 0
    for pkg in sorted(missing):
        for rel in missing[pkg]:
            print(f"{pkg}: {rel}")
    total = sum(len(files) for files in missing.values())
    print(f"bundle data check: {total} missing runtime files in {len(missing)} packages")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
