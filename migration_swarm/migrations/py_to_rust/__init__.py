"""py-to-rust pack: the functions the core calls. All Python/Rust knowledge lives in this package.

Each Python module moves into one PyO3 extension crate (`rust/`); its .py file becomes a shim that re-exports the
Rust module, so the package's imports, API and unchanged test suite judge every step. See docs/PLAN_py_to_rust.md."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from migration_swarm.core import integrity
from migration_swarm.core.context import RepoSpec, RunContext
from migration_swarm.core.testresults import TestResult
from migration_swarm.migrations.py_to_rust import analyzer, judge as judge_mod, prompts, rust
from migration_swarm.migrations.py_to_rust import setup_step as setup_mod
from migration_swarm.migrations.py_to_rust.fixer import fixer  # noqa: F401  (core tail-agent hook)

NAME = "py-to-rust"
DESCRIPTION = "Python -> Rust (PyO3 extension in place, module by module, Python API and tests unchanged)"
INTENT_HINT = ("Ports a pure-Python package's modules to Rust inside one PyO3 extension crate; each .py becomes a "
               "shim re-exporting the Rust module, so imports, the public API and the unchanged pytest suite keep "
               "working. Covers requests like 'rewrite in Rust', 'port to Rust', 'speed this up with Rust'. Needs "
               "one top-level package and a pytest suite.")
ESCAPE_KEYS = rust.ESCAPE_KEYS
OUTPUT_EXPANSION = 3  # a Rust module plus its shim runs ~3x the Python it replaces: sizes the worker's output cap


def detect_repo_spec(repo: Path, source_dirs: list[str] | None = None) -> RepoSpec:
    """Defaults when the CLI isn't told how to install/test the repo: a venv in the repo with pytest (the package
    itself is imported from the tree, never installed, so the tests see the migrated code)."""
    deps: list[str] = []
    pp = repo / "pyproject.toml"
    if pp.exists():
        deps = list((tomllib.loads(pp.read_text()).get("project") or {}).get("dependencies") or [])
    req = " ".join(f"'{d}'" for d in deps)
    install = f"python -m venv .venv && .venv/bin/pip install -q pytest {req}".strip()
    dirs = source_dirs or [d for d in ("src",) if (repo / d).is_dir()] or ["."]
    roots = ":".join(dirs)
    tests = [f"{d}/**" for d in ("test", "tests", "testing") if (repo / d).is_dir()]
    tests += [f for f in ("conftest.py", "pytest.ini", ".pytest.ini", "tox.ini") if (repo / f).exists()]
    return RepoSpec(image="python:3.12-bookworm", install=install, test_runner="pytest", source_dirs=dirs,
                    test=f"PYTHONPATH={roots} .venv/bin/python -m pytest -p no:cacheprovider -q", test_paths=tests)


def analyze(ctx: RunContext) -> dict:
    a = analyzer.analyze(ctx)
    (ctx.run_dir / "analysis.json").write_text(json.dumps(a, indent=1))
    return a


def _analysis(ctx: RunContext) -> dict:
    return json.loads((ctx.run_dir / "analysis.json").read_text())


def setup(ctx: RunContext) -> dict:
    return setup_mod.setup(ctx, _analysis(ctx))


def _source(ctx: RunContext, setup_info: dict, f: str) -> str:
    return ctx.git("show", f"{setup_info['setup_commit']}:{f}") + "\n"


def worker_prompt(ctx: RunContext, setup_info: dict, unit_files: list[str], retry: dict | None, degraded: bool):
    a = _analysis(ctx)
    deps = sorted({d for f in unit_files for d in a["edges"].get(f, []) if d not in unit_files})
    dependents = sorted({f for f, ds in a["edges"].items() for d in ds if d in unit_files and f not in unit_files})
    shared = ctx.workdir / rust.SHARED
    return prompts.worker_messages(
        analysis=a, setup_info=setup_info, py_files=unit_files,
        sources={f: _source(ctx, setup_info, f) for f in unit_files}, api=setup_info["api"],
        deps={d: (ctx.workdir / d).read_text()[:12000] for d in deps},
        shared=shared.read_text() if shared.exists() else None, dependents=dependents, retry=retry, degraded=degraded)


def parse_worker_output(text: str, unit_files: list[str], previous: dict[str, str] | None = None, *,
                        outcomes: dict | None = None):
    # unit_files are .py paths; the reply must carry each module's .rs too. The analysis is not at hand here, so
    # the .rs names come from the file headers the reply uses (validated by the judge against the module names).
    rs = [p for p in re.findall(r"(?://|#)\s*file:\s*(\S+\.rs)", text)] or [p for p in (previous or {}) if p.endswith(".rs")]
    expected = [*unit_files, *[p for p in dict.fromkeys(rs) if p.startswith(f"{rust.CRATE}/src/") and p != rust.SHARED]]
    return prompts.parse_worker_output(text, expected, previous, outcomes=outcomes)


PATTERNS = {  # facts the triage model uses to spot units that are hard to port
    "class": re.compile(r"^\s*class\s", re.M),
    "dunder methods": re.compile(r"def __(?!init__)\w+__\("),
    "dynamic attributes": re.compile(r"\b(getattr|setattr|__getattr__|__dict__|globals\(\))"),
    "callbacks": re.compile(r"\bcallable\(|\bfunctools\b|\blambda\b"),
    "regex": re.compile(r"\bre\.(compile|sub|match|search|findall)"),
    "mutable module state": re.compile(r"^[A-Z_]+\s*=\s*[\[{(]|^\w+\s*=\s*(set|dict|list)\(", re.M),
}


def triage_context(ctx: RunContext, setup_info: dict, unit_files: dict[str, list[str]], limit_chars: int = 70000) -> str:
    a = _analysis(ctx)
    dependents = {f: 0 for f in a["files"]}
    for ds in a["edges"].values():
        for d in ds:
            dependents[d] += 1
    order = sorted(unit_files, key=lambda u: -sum(dependents.get(f, 0) * 50 + a["loc"].get(f, 0) for f in unit_files[u]))
    per_unit = max(800, (limit_chars - 8000) // max(len(order), 1))
    lines = [f"{len(a['files'])} modules, {a['total_loc']} lines, {len(unit_files)} units, package `{setup_info['package']}`.",
             "Rules every unit must pass (enforced by the judge):\n" + prompts.WORKER_SYSTEM.split("Rules:\n", 1)[1].format(
                 package=setup_info["package"], lib=rust.LIB, pyo3=rust.PYO3, rust=rust.TOOLCHAIN_VERSION),
             "Units, most depended-on first:"]
    for uid in order:
        fs = unit_files[uid]
        src = "".join(_source(ctx, setup_info, f) for f in fs)
        found = [n for n, rx in PATTERNS.items() if rx.search(src)]
        head = (f"### {uid} ({sum(a['loc'].get(f, 0) for f in fs)} lines; imported by "
                f"{sum(dependents.get(f, 0) for f in fs)} modules" + (f"; patterns: {', '.join(found)}" if found else "") + ")")
        room = per_unit - len(head)
        lines.append(head + ("\n```python\n" + src[:room] + ("\n# ..." if len(src) > room else "") + "\n```" if room > 200 else ""))
    return "\n\n".join(lines)


def judge(ctx: RunContext, setup_info: dict, unit_files: dict[str, list[str]], candidates: dict[str, dict],
          accepted_units: list[str], layer: int) -> dict[str, dict]:
    verdicts = judge_mod.judge_round(ctx, setup_info=setup_info, analysis=_analysis(ctx), unit_files=unit_files,
                                     candidates=candidates, accepted_units=accepted_units, layer=layer)
    return {uid: v.to_json() for uid, v in verdicts.items()}


def contract_prompt(ctx: RunContext, setup_info: dict) -> tuple[str, str]:
    a = _analysis(ctx)
    return prompts.contract_messages(analysis=a, sources={f: _source(ctx, setup_info, f)[:20000] for f in a["files"]})


def apply_contract(ctx: RunContext, setup_info: dict, text: str) -> list[str]:
    """Write shared.rs and check it builds with no escapes. Returns rejection reasons (empty = accepted)."""
    content = prompts.parse_contract(text)
    if content is None:
        return ["no ```rust block for rust/src/shared.rs in the reply"]
    if len(rust.code_only(content).strip()) == 0:
        return []  # nothing shared: no file
    p = ctx.workdir / rust.SHARED
    previous = p.read_text() if p.exists() else None
    p.write_text(content)
    a = _analysis(ctx)
    judge_mod.regenerate_lib(ctx, a)
    so, errors = rust.build(ctx)
    counts, sites = rust.scan_rust(content, a["packages"])
    reasons = [e["rendered"][:1500] for e in errors[:10]]
    reasons += [f"{k} is not allowed in shared.rs" for k, n in counts.items() if n and k != "py_callback"]
    if re.search(r"#\[py(function|module)\]", content):
        reasons.append("shared.rs must not define #[pyfunction] or #[pymodule]")
    if reasons:
        if previous is None:
            p.unlink()
        else:
            p.write_text(previous)
        judge_mod.regenerate_lib(ctx, a)
    else:
        ctx.commit("migration-swarm: shared Rust types", paths=(rust.SHARED, f"{rust.CRATE}/src/lib.rs"))
    return reasons


def contract_text(ctx: RunContext, setup_info: dict) -> str | None:
    p = ctx.workdir / rust.SHARED
    return p.read_text() if p.exists() else None


def report_final(fin: dict) -> list[str]:
    t = fin["tests"]
    return [f"- release build: **{'ok' if fin['build_ok'] else 'FAILED'}**  ·  modules in Rust: "
            f"{fin['ported_modules']} of {fin['source_modules']}  ·  left in Python: {len(fin['remaining_python'])}",
            f"- tests on the migrated code: passed {t['passed']}, failed {t['failed']}, skipped {t['skipped']}  ·  "
            f"matches baseline: **{fin['tests_match_baseline']}**",
            f"- escapes: {fin['escapes_total'] or 'none'}",
            f"- protected test files changed: {fin['protected_changed'] or 'none'}"]


def finalize(ctx: RunContext, setup_info: dict) -> dict:
    """Full release build, the whole suite with it, and a commit (Cargo.lock included; the .so is a build artifact)."""
    a = _analysis(ctx)
    judge_mod.regenerate_lib(ctx, a)
    so, errors = rust.build(ctx, release=True)
    tests = (setup_mod.run_tests(ctx, setup_mod.build_overlay(ctx, {setup_info["so_path"]: so}, name="final_overlay"))
             if so else TestResult(ok=False, tail="release build failed"))
    baseline = TestResult(**setup_info["baseline"])
    ported = judge_mod.migrated(ctx, a)
    totals: dict[str, int] = {}
    for f in ported:
        for path, scan in ((f, rust.scan_shim((ctx.workdir / f).read_text())[0]),
                           (judge_mod.rs_for(a, f), rust.scan_rust((ctx.workdir / judge_mod.rs_for(a, f)).read_text(),
                                                                   a["packages"])[0])):
            for k, n in scan.items():
                totals[k] = totals.get(k, 0) + n
    protected = integrity.verify(ctx.workdir, setup_info["protected"])
    ctx.commit("migration-swarm: finalize", f"{len(ported)} of {len(a['files'])} modules in Rust; release build "
               f"{'ok' if so else 'failed'}; tests passed={tests.passed} (baseline {baseline.passed})")
    return {"build_ok": so is not None, "build_errors": [e["rendered"][:800] for e in errors[:10]],
            "ported_modules": len(ported), "source_modules": len(a["files"]),
            "remaining_python": [f for f in a["files"] if f not in ported],
            "tests": tests.to_json(), "tests_match_baseline": tests.no_worse_than(baseline),
            "escapes_total": {k: n for k, n in totals.items() if n}, "protected_changed": protected,
            "branch": ctx.git("rev-parse", "--abbrev-ref", "HEAD"), "commit": ctx.git("rev-parse", "HEAD")}


# ---- eval harness surface. Imported lazily: the agent's self-check imports this package with the stdlib only.
def _ev():
    import importlib
    return importlib.import_module("migration_swarm.migrations.py_to_rust.evaluate")


EVAL_DEFINITIONS = """success          release build ok, tests no worse than baseline, no test file changed, every module's API
                 unchanged and every module ported
ported           modules whose .rs exists and whose shim and .rs are within the escape budgets / modules to port
python left      statements left in shims beyond imports, re-exports, docstrings and exception classes
api changes      modules whose public API differs from the original (or fail to import)"""

EVAL_TABLE = [
    ("success", "success", "pct"),
    ("tests equal", "tests_equal", "pct"),
    ("ported", "ported_share", "pct"),
    ("python left", "python_left", "num"),
    ("api changes", "api_changes", "num"),
    ("test files changed", "test_violations", "num"),
    ("cost", "cost_usd", "usd"),
    ("wall s", "wall_s", "num"),
]

BASELINES = {"claude-single": lambda *a: _ev().run_claude(*a),
             "swarm-cc": lambda *a, **k: _ev().run_swarm_cc(*a, **k)}


def eval_prepare(*a):
    return _ev().prepare(*a)


def eval_score(*a):
    return _ev().score(*a)


def eval_flatten(*a):
    return _ev().flatten(*a)
