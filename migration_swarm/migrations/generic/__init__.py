"""generic pack: any migration described in plain English, judged only by the repo's own unchanged tests.

The request text is `cfg["goal"]`; `cfg["source_ext"]` picks the files to migrate (e.g. [".js"]) and an optional
`cfg["target_ext"]` renames each one (".js" -> ".ts"). Every file is a unit. The judge writes the candidates, runs
the test suite in Docker, bisects regressions to units, and rejects any change to protected test files. Specific
packs (js-to-ts, py-to-rust) add migration-specific checks on top of this; use them when they fit."""

from __future__ import annotations

import collections
import re
from pathlib import Path

from migration_swarm.core import integrity, sandbox
from migration_swarm.core.bisect import bisect
from migration_swarm.core.context import RepoSpec, RunContext
from migration_swarm.core.edits import parse_reply
from migration_swarm.core.testresults import TestResult, parse

NAME = "generic"
OUTPUT_EXPANSION = 2  # target languages are often wordier than the source (Python -> Go/Java/Rust): sizes the worker's output cap
DESCRIPTION = "Any migration described in plain English, file by file, judged only by the repo's own unchanged tests"
INTENT_HINT = ("Use when no more specific migration fits. Needs a test suite that covers the code and a Docker image "
               "with the toolchain for both the old and the new code. Set goal (the request, precise), source_ext "
               "(extensions of the files to migrate, e.g. [\".js\"]) and target_ext (new extension if files are "
               "renamed, e.g. \".ts\", else null).")
ESCAPE_KEYS: list[str] = []  # shortcut: no migration-specific cheat checks, only tests; add patterns per request later
TEST_RE = (r"(^|/)(tests?|__tests__|spec|testing)/|\.(test|spec)\.[^/]+$|(^|/)test_[^/]*\.py$|_test\.(py|go)$"
           r"|(^|/)conftest\.py$")
LANGS = {k: "" for k in ("ts", "typescript", "js", "javascript", "python", "py", "rust", "rs", "go", "java", "kotlin",
                          "ruby", "rb", "php", "csharp", "cs", "cpp", "c", "swift", "scala", "text", "code", "")}

SYSTEM = """You migrate a codebase one file at a time. The migration: {goal}

Rules:
1. Behaviour stays identical: the repo's unchanged test suite must pass with your file in place, together with files other workers migrate in parallel.
2. Keep every name other files import from this one, so they keep working whether or not they are migrated yet.
3. Do the whole migration for this file; no TODOs, no stubs, no commented-out code.
4. Never touch tests.
5. Reply with each output file in full, in a fenced block whose first line names it (`// file: <path>` or `# file: <path>`). Write exactly the paths you are given."""


def _target(cfg: dict, f: str) -> str:
    t = cfg.get("target_ext")
    return str(Path(f).with_suffix(t)) if t else f


def detect_repo_spec(repo: Path, source_dirs: list[str] | None = None) -> RepoSpec | None:
    """Install and test commands for repos the specific packs know (Node, Python); None otherwise, and the caller
    passes --image/--install/--test/--test-runner."""
    if (repo / "package.json").exists():
        from migration_swarm.migrations.js_to_ts import detect_repo_spec as node
        return node(repo, source_dirs)
    if any((repo / f).exists() for f in ("pyproject.toml", "setup.py", "setup.cfg")):
        from migration_swarm.migrations.py_to_rust import detect_repo_spec as python
        return python(repo, source_dirs)
    return None


def analyze(ctx: RunContext) -> dict:
    rx = re.compile(TEST_RE)
    tracked = [f for f in ctx.git("ls-files").splitlines()
               if any(f == d or f.startswith(d.rstrip("/") + "/") or d == "." for d in ctx.repo.source_dirs)
               and not rx.search(f)]
    exts = ctx.cfg.get("source_ext") or [collections.Counter(Path(f).suffix for f in tracked if Path(f).suffix)
                                         .most_common(1)[0][0]]
    files = sorted(f for f in tracked if Path(f).suffix in exts)
    loc = {f: sum(1 for ln in (ctx.workdir / f).read_text(errors="replace").splitlines() if ln.strip()) for f in files}
    # shortcut: no import graph, so all files start at once against the others' current code; add a per-language
    # import scan when a migration needs dependents ordered after their imports.
    return {"files": files, "edges": {f: [] for f in files}, "loc": loc, "total_loc": sum(loc.values()), "cycles": []}


def _tests(ctx: RunContext) -> TestResult:
    names = " -rfE" if ctx.repo.test_runner == "pytest" else ""
    r = sandbox.run(ctx.workdir, ctx.repo.image, ctx.repo.test + names, network=False, ephemeral=True,
                    timeout_s=int((ctx.cfg.get("judge") or {}).get("test_timeout_s", 3600)))
    return parse(ctx.repo.test_runner, r.output, r.ok, r.duration_s)


def setup(ctx: RunContext) -> dict:
    if not ctx.cfg.get("goal"):
        raise ValueError("the generic migration needs a goal: the request in plain English (cfg goal / --goal)")
    sandbox.ensure_cache_volume()
    r = sandbox.run(ctx.workdir, ctx.repo.image, ctx.repo.install, network=True, timeout_s=2400)
    if not r.ok:
        raise RuntimeError(f"install failed:\n{r.output[-3000:]}")
    baseline = _tests(ctx)
    ctx.log(f"setup: baseline ok={baseline.ok} passed={baseline.passed} failed={baseline.failed}")
    if not baseline.ok:
        raise RuntimeError(f"the test suite does not pass on the untouched repo: {baseline.tail[-1500:]}")
    protected = integrity.snapshot(ctx.workdir, ctx.repo.test_paths, regex=TEST_RE)
    ctx.commit("migration-swarm: setup")
    return {"setup_commit": ctx.git("rev-parse", "HEAD"), "baseline": baseline.to_json(), "protected": protected}


def worker_prompt(ctx: RunContext, setup_info: dict, unit_files: list[str], retry: dict | None, degraded: bool):
    commit = setup_info["setup_commit"]
    parts = [f"Migrate {', '.join(f'`{f}` -> `{_target(ctx.cfg, f)}`' for f in unit_files)}."]
    parts += [f"`{f}`:\n```\n{ctx.git('show', f'{commit}:{f}')}\n```" for f in unit_files]
    if retry:
        parts.append("Your previous attempt was rejected:\n" + "\n".join(f"- {r}" for r in retry.get("reasons", [])))
        parts += [f"Your previous `{p}`:\n```\n{c}```" for p, c in (retry.get("previous") or {}).items()]
        parts.append("Fix it with SEARCH/REPLACE blocks (`<<<<<<< SEARCH <path>`, the exact old lines, `=======`, "
                     "the new lines, `>>>>>>> REPLACE`) or send the file in full.")
    return SYSTEM.format(goal=ctx.cfg["goal"]), "\n\n".join(parts)


def parse_worker_output(text: str, unit_files: list[str], previous: dict[str, str] | None = None, *,
                        outcomes: dict | None = None):
    """The hook gets no run config, so any path that renames one of the unit's files (same path, other extension)
    is accepted here; the judge then requires the exact target paths."""
    stems = {str(Path(f).with_suffix("")) for f in unit_files}
    named = [*re.findall(r"(?m)^\s*(?://|#)\s*file:\s*(\S+)", text), *(previous or {})]
    expected = sorted({p for p in named if str(Path(p).with_suffix("")) in stems}) or list(unit_files)
    return parse_reply(text, expected, previous, langs=LANGS, outcomes=outcomes)


def _put(ctx: RunContext, commit: str, files: list[str], new: dict[str, str] | None) -> None:
    """Write a unit's migrated files (new) or restore its originals (None)."""
    for f in files:
        t = ctx.workdir / _target(ctx.cfg, f)
        if new is None:
            if t != ctx.workdir / f and t.exists():
                t.unlink()
            ctx.git("checkout", commit, "--", f)
        else:
            if t != ctx.workdir / f:
                (ctx.workdir / f).unlink(missing_ok=True)
            t.write_text(new[_target(ctx.cfg, f)])


def judge(ctx: RunContext, setup_info: dict, unit_files: dict[str, list[str]], candidates: dict[str, dict],
          accepted_units: list[str], layer: int) -> dict[str, dict]:
    commit = setup_info["setup_commit"]
    baseline = TestResult(**setup_info["baseline"])
    verdicts = {uid: {"accepted": True, "reasons": [], "escapes": {}} for uid in candidates}
    for uid, c in candidates.items():
        missing = [t for f in unit_files[uid] if (t := _target(ctx.cfg, f)) not in c["files"]]
        if missing:
            verdicts[uid] = {"accepted": False, "reasons": [f"no file for {', '.join(missing)}"], "escapes": {}}
    testable = [u for u, v in verdicts.items() if v["accepted"]]

    def run_with(included: list[str]) -> TestResult:
        for u in testable:
            _put(ctx, commit, unit_files[u], candidates[u]["files"] if u in included else None)
        ctx.emit("judge_step", step="tests", detail=f"{len(included)} of {len(testable)} candidate units")
        return _tests(ctx)

    good, bad, last, runs = bisect(testable, run_with, baseline, int(ctx.cfg["judge"]["bisect_max_test_runs"]))
    for u in bad:
        r = last[u]
        verdicts[u] = {"accepted": False, "escapes": {}, "reasons": [
            f"tests regressed with this file: passed {r.passed} (baseline {baseline.passed}), failed {r.failed}; "
            + ("failing: " + "; ".join(r.failing[:8]) if r.failing else "output tail: " + r.tail[-1500:])]}
    changed = integrity.verify(ctx.workdir, setup_info["protected"])
    for key in changed:
        ctx.git("checkout", commit, "--", key, check=False)
    for u in candidates:
        if changed and verdicts[u]["accepted"]:
            verdicts[u] = {"accepted": False, "escapes": {}, "reasons": [f"protected test files changed: {changed[:5]}"]}
        _put(ctx, commit, unit_files[u], candidates[u]["files"] if verdicts[u]["accepted"] else None)
    ok = sorted(u for u, v in verdicts.items() if v["accepted"])
    ctx.log(f"judge: layer {layer}: {len(ok)} of {len(candidates)} accepted, {runs} test runs")
    if ok:
        ctx.commit(f"migration-swarm: accept {len(ok)} units", "\n".join(ok))
    return verdicts


def finalize(ctx: RunContext, setup_info: dict) -> dict:
    tests = _tests(ctx)
    left = None
    if ctx.cfg.get("target_ext"):  # renamed migrations can count what is left; in-place ones cannot tell
        left = [f for f in ctx.git("ls-files").splitlines()
                if Path(f).suffix in (ctx.cfg.get("source_ext") or []) and not re.search(TEST_RE, f)]
    protected = integrity.verify(ctx.workdir, setup_info["protected"])
    ctx.commit("migration-swarm: finalize")
    return {"tests_match_baseline": tests.no_worse_than(TestResult(**setup_info["baseline"])),
            "tests_passed": tests.passed, "protected_changed": protected, "source_files_left": left,
            "commit": ctx.git("rev-parse", "HEAD")}
