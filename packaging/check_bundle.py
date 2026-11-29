"""Bundle data check: compare a frozen build's ``_internal`` folder with the site-packages it came from.

PyInstaller only bundles what its import tracing sees. Package data that a library reads by path at
runtime (for example ``tld/res/*.txt``) is silently absent when the spec does not list the package, and
the frozen app then degrades without an error. This script lists such gaps after every build.

Standard library only, so it runs with any Python: ``python packaging/check_bundle.py dist\\awareness-markets``.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import sys
import sysconfig
from pathlib import Path, PurePosixPath

# Build-time or non-runtime files: a missing one is not a runtime gap.
NON_RUNTIME_SUFFIXES = {
    ".py", ".pyc", ".pyi", ".pyx", ".pxd", ".pxi", ".h", ".hpp", ".cuh", ".c", ".cpp",
    ".lib", ".a", ".exp", ".def", ".exe", ".md", ".rst",
}
NON_RUNTIME_PARTS = {"__pycache__", "tests", "test", "testing", "docs", "examples", "include"}
NON_RUNTIME_DIR_SUFFIXES = (".dist-info", ".egg-info")
# PyInstaller relocates native libraries into _internal, so these are checked by file name instead.
NATIVE_SUFFIXES = {".pyd", ".dll", ".so"}

IGNORE_FILE = Path(__file__).resolve().parent / "bundle_ignore.txt"

# First module name of each import statement, at any indentation (approximates PyInstaller's tracing).
_IMPORT_RE = re.compile(rb"^[ \t]*(?:from|import)[ \t]+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)


def _internal_dir(dist: Path) -> Path:
    return dist if dist.name == "_internal" else dist / "_internal"


def _default_site_dirs() -> list[Path]:
    paths = sysconfig.get_paths()
    dirs = [Path(paths["purelib"]), Path(paths["platlib"])]
    return list(dict.fromkeys(dirs))  # purelib and platlib are often the same folder


def _is_runtime_file(rel: PurePosixPath) -> bool:
    if rel.suffix in NON_RUNTIME_SUFFIXES:
        return False
    if any(part in NON_RUNTIME_PARTS or part.endswith(NON_RUNTIME_DIR_SUFFIXES) for part in rel.parts):
        return False
    return True


def _read_ignore_file(path: Path) -> list[str]:
    if not path.is_file():
        return []
    patterns = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            patterns.append(line)
    return patterns


def _find_site_package(pkg: str, site_dirs: list[Path]) -> Path | None:
    for site in site_dirs:
        if (site / pkg / "__init__.py").is_file():
            return site / pkg
    return None


def _imported_top_level_names(package_dir: Path) -> set[str]:
    names: set[str] = set()
    for py in package_dir.rglob("*.py"):
        try:
            names.update(m.decode("ascii") for m in _IMPORT_RE.findall(py.read_bytes()))
        except OSError:
            continue
    return names


def find_missing(internal: Path, site_dirs: list[Path], ignore: list[str]) -> dict[str, list[str]]:
    """Return ``{package: [relative paths]}`` of runtime files in site-packages that the bundle lacks.

    Candidates are the package folders in ``_internal`` plus the packages those folders import directly.
    The second part matters: PyInstaller keeps a package's code in the archive, so a package with no
    folder in ``_internal`` can still be bundled, and its data can still be missing (``tld`` in courlan).
    """
    names_in_bundle: set[str] | None = None  # built lazily: only needed when a native library is missing
    bundled_names = {p.name for p in internal.iterdir() if p.is_dir()}
    imported: set[str] = set()
    for pkg in bundled_names:
        site_pkg = _find_site_package(pkg, site_dirs)
        if site_pkg is not None:
            imported |= _imported_top_level_names(site_pkg)
    candidates = sorted(bundled_names | imported)

    missing: dict[str, list[str]] = {}
    for pkg in candidates:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a PyInstaller bundle for runtime data missing from the spec.")
    parser.add_argument("dist", type=Path, help="the dist\\awareness-markets folder (or its _internal folder)")
    parser.add_argument(
        "--site-packages", action="append", type=Path, metavar="DIR",
        help="site-packages folder the bundle was built from (repeatable; default: this interpreter's)",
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

    missing = find_missing(internal, site_dirs, ignore)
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
