# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the awareness-markets sidecar (onedir, CPU-only).

Build (from the repository root, with the project virtualenv):
    .venv\\Scripts\\python.exe -m PyInstaller --noconfirm --clean packaging\\awareness-markets.spec
Output: dist\\awareness-markets\\awareness-markets.exe (+ _internal\\).
After every build run ``.venv\\Scripts\\python.exe packaging\\check_bundle.py dist\\awareness-markets`` (the build venv, which has PyInstaller); it must report OK.

What is bundled:
* the whole ``src/awareness/markets/data`` tree (YAML rules, entity tables, model heads),
* every ``awareness.markets`` submodule (collectors and routes are imported by name),
* data files of the third-party packages that need them at runtime.
What is NOT bundled: Hugging Face model weights (FinBERT, the embedder). They are
downloaded on first run into ``HF_HOME`` (the showme client points it at the
per-user data folder); until then the service runs its rule-based fallbacks and
reports it as `nlp` in /v1/markets/health and `meta.nlp` in /v1/markets/status.
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821  (SPECPATH is set by PyInstaller)
SRC = ROOT / "src"
DATA = SRC / "awareness" / "markets" / "data"

PKG = SRC / "awareness" / "markets"
# Every non-Python file of the package, not only data/: nlp/finance_lexicon.yaml and other
# package-local resources are read at runtime (a missing lexicon disables the news pipeline).
datas = [(str(DATA), "awareness/markets/data")]
for path in PKG.rglob("*"):
    if path.is_file() and path.suffix not in {".py", ".pyc"} and "__pycache__" not in path.parts and DATA not in path.parents:
        datas.append((str(path), str(path.parent.relative_to(SRC)).replace("\\", "/")))
for pkg in ("transformers", "tokenizers", "certifi", "exchange_calendars", "tldextract", "trafilatura",
            "justext", "courlan", "htmldate", "dateparser", "feedparser", "tld"):
    try:
        datas += collect_data_files(pkg, include_py_files=False)
    except Exception as exc:  # an optional package may be absent; the build must not fail for it
        print(f"WARNING: collect_data_files({pkg!r}) failed: {exc}")

hiddenimports = collect_submodules("awareness.markets")
for pkg in ("uvicorn", "exchange_calendars", "pydantic_settings", "tldextract"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception as exc:
        print(f"WARNING: collect_submodules({pkg!r}) failed: {exc}")

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "awareness_markets_entry.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    # GUI stacks and Triton are never used. Do NOT exclude torch.cuda: `import torch` imports it
    # even on CPU-only builds, and excluding it makes FinBERT and the embedder fall back in the app.
    excludes=["tkinter", "matplotlib", "IPython", "notebook", "triton"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="awareness-markets",
    console=True,
    upx=False,
    codesign_identity=None,
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="awareness-markets",
)
