"""judge (py-to-rust): deterministic accept/reject for one round of candidate units. No LLM.

Per round:
 1. write each candidate's files (rust/src/<mod>.rs and the rewritten shim <mod>.py) and regenerate lib.rs;
 2. one offline cargo build: compiler errors attributed to the unit whose .rs they are in;
 3. escape scan of the .rs (unwrap, unsafe, embedded Python, ...) and of the shim (Python logic kept);
 4. API parity: every name the original module defined still exists with the same kind and signature;
 5. the suite with the built extension in place; on a regression, bisection isolates the culprit units;
 6. test files byte-identical to the setup snapshot;
 7. rejected units go back to their original .py (and lose their .rs); accepted ones are committed.
"""

from __future__ import annotations

import collections
import json
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from migration_swarm.core import integrity
from migration_swarm.core.context import RunContext
from migration_swarm.core.testresults import TestResult
from migration_swarm.migrations.py_to_rust import rust
from migration_swarm.migrations.py_to_rust import setup_step as setup_mod

REJECTING = ("py_eval", "unsafe")  # never allowed, degraded or not


@dataclass
class Verdict:
    accepted: bool
    reasons: list[str] = field(default_factory=list)
    escapes: dict = field(default_factory=dict)
    escape_sites: list = field(default_factory=list)
    tests: str = ""
    collateral: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)


def rs_for(analysis: dict, py: str) -> str:
    return rust.rs_path(rust.rs_module(analysis["modules"][py]))


def unit_paths(analysis: dict, py_files: list[str]) -> list[str]:
    """The files a unit owns: each module's shim (.py) and its Rust module (.rs)."""
    return [p for f in py_files for p in (f, rs_for(analysis, f))]


def migrated(ctx: RunContext, analysis: dict) -> list[str]:
    """Source modules with Rust behind them (their .rs exists in the tree)."""
    return [f for f in analysis["files"] if (ctx.workdir / rs_for(analysis, f)).exists()]


def regenerate_lib(ctx: RunContext, analysis: dict) -> None:
    names = [rust.rs_module(analysis["modules"][f]) for f in migrated(ctx, analysis)]
    lib = ctx.workdir / rust.CRATE / "src" / "lib.rs"
    shared = (ctx.workdir / rust.CRATE / "src" / "shared.rs").exists()
    lib.write_text(rust.lib_rs(names, shared))


def revert_unit(ctx: RunContext, commit: str, analysis: dict, py_files: list[str]) -> None:
    """Back to the original Python: the setup commit has every .py as it was and no .rs."""
    for f in py_files:
        rs = ctx.workdir / rs_for(analysis, f)
        if rs.exists():
            rs.unlink()
        ctx.git("checkout", commit, "--", f)


def write_unit(ctx: RunContext, files: dict[str, str]) -> None:
    for path, content in files.items():
        p = ctx.workdir / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def api_reasons(original: dict, now: dict) -> list[str]:
    """Names the original module defined (api_list.py entries) that are now missing or differ in kind, parameters,
    public members or value type."""
    if "__error__" in now:
        return [f"importing the module fails: {now['__error__']}"]
    out = []
    for name, o in sorted(original.items()):
        n = now.get(name)
        if n is None or n.get("kind") == "missing":
            out.append(f"`{name}` ({o['kind']}) is no longer defined by the module")
        elif o["kind"] != n["kind"]:
            out.append(f"`{name}` was a {o['kind']} and is now a {n['kind']}")
        elif o["kind"] == "callable" and o.get("params") is not None and o["params"] != n.get("params"):
            out.append(f"`{name}` parameters changed: original {_params(o['params'])}, now "
                       f"{_params(n.get('params'))} (keep names, order, kinds and which have defaults; use "
                       f"#[pyo3(signature = (...))])")
        elif o["kind"] == "class":
            lost = sorted(set(o.get("members", [])) - set(n.get("members", [])))
            if lost:
                out.append(f"class `{name}` lost public members: {', '.join(lost[:20])}")
        elif o["kind"] == "value" and o.get("type") != n.get("type"):
            out.append(f"`{name}` was a {o.get('type')} and is now a {n.get('type')} (keep the same Python type)")
    return out


def _params(ps: list | None) -> str:
    if ps is None:
        return "(no signature: add #[pyo3(signature = (...))])"
    return "(" + ", ".join(("*" if k == "VAR_POSITIONAL" else "**" if k == "VAR_KEYWORD" else "")
                           + n + ("=..." if d else "") + (" [keyword-only]" if k == "KEYWORD_ONLY" else "")
                           for n, k, d in ps) + ")"


def decide(*, py_files: list[str], analysis: dict, errors: list[dict], scans: dict[str, tuple[dict, list]],
           api: list[str], budgets: dict, lifted: dict) -> Verdict:
    reasons: list[str] = []
    totals: collections.Counter = collections.Counter()
    sites: list = []
    for f in py_files:
        rs = rs_for(analysis, f)
        errs = [e for e in errors if e["file"] == rs]
        for e in errs[:12]:
            reasons.append(e["rendered"][:1500])
        if len(errs) > 12:
            reasons.append(f"{rs}: ... and {len(errs) - 12} more compiler errors")
        for path in (f, rs):
            counts, ss = scans.get(path, ({}, []))
            totals.update(counts)
            sites += [{**s, "file": path} for s in ss]
    reasons += api
    for kind, n in sorted(totals.items()):
        allowed = 0 if kind in REJECTING else lifted.get(kind, budgets.get(kind, 0))
        if n > allowed:
            where = ", ".join([f"{s['file']}:{s['line']}" for s in sites if s["kind"] == kind][:10])
            reasons.append(f"escape budget exceeded: {kind} = {n} (allowed {allowed}) at {where}")
    return Verdict(accepted=not reasons, reasons=reasons, escapes=dict(totals), escape_sites=sites)


def static_verdicts(ctx: RunContext, setup_info: dict, analysis: dict, units: dict[str, list[str]],
                    candidates: dict[str, dict], lifted_degraded: dict) -> tuple[dict[str, Verdict], Path | None, list]:
    """Build, scan and API-check candidates already written to the tree (no tests). Returns the verdicts, the built
    extension (None if the crate does not build) and compiler errors in files outside this round."""
    regenerate_lib(ctx, analysis)
    ctx.emit("judge_step", step="build", detail=f"cargo build with {len(candidates)} candidate units")
    so, errors = rust.build(ctx)
    mine = {rs_for(analysis, f) for uid in candidates for f in units[uid]}
    unowned = [e for e in errors if e["file"] not in mine]
    scans = {}
    pkgs = analysis["packages"]
    for uid in candidates:
        for f in units[uid]:
            scans[f] = rust.scan_shim((ctx.workdir / f).read_text())[:2]
            rs = ctx.workdir / rs_for(analysis, f)
            scans[rs_for(analysis, f)] = rust.scan_rust(rs.read_text(), pkgs) if rs.exists() else ({}, [])
    apis: dict[str, dict] = {}
    if so is not None:
        ctx.emit("judge_step", step="api", detail="API parity against the original modules")
        overlay = setup_mod.build_overlay(ctx, {setup_info["so_path"]: so}, name="api_overlay")
        mods = [analysis["modules"][f] for uid in candidates for f in units[uid]]
        apis = setup_mod.python_api(ctx, mods, setup_info["import_roots"], overlay)
    verdicts = {}
    for uid, cand in candidates.items():
        api = []
        for f in units[uid]:
            m = analysis["modules"][f]
            if so is not None:
                api += api_reasons(setup_info["api"].get(m, {}), apis.get(m, {"__error__": "not listed"}))
            missing = [p for p in unit_paths(analysis, [f]) if not (ctx.workdir / p).exists()]
            api += [f"`{p}` is missing from your reply" for p in missing]
        if so is None and not any(e["file"] in {rs_for(analysis, f) for f in units[uid]} for e in errors):
            api.append("the crate does not build with this unit: " + "\n\n".join(e["rendered"][:1200] for e in unowned[:5]))
        verdicts[uid] = decide(py_files=units[uid], analysis=analysis, errors=errors, scans=scans, api=api,
                               budgets=ctx.cfg["escape_budgets"],
                               lifted=lifted_degraded if cand.get("degraded") else {})
    return verdicts, so, unowned


def judge_round(ctx: RunContext, *, setup_info: dict, analysis: dict, unit_files: dict[str, list[str]],
                candidates: dict[str, dict], accepted_units: list[str], layer: int) -> dict[str, Verdict]:
    """candidates: uid -> {"files": {path: content}, "degraded": bool}. unit_files: uid -> original .py paths."""
    commit = setup_info["setup_commit"]
    lifts = ctx.cfg["degraded_lifts"]
    lifted = dict(lifts) if isinstance(lifts, dict) else {k: 10**6 for k in lifts}
    baseline = TestResult(**setup_info["baseline"])
    for uid in candidates:
        revert_unit(ctx, commit, analysis, unit_files[uid])
    for cand in candidates.values():
        write_unit(ctx, cand["files"])

    # A compile error in one unit fails the whole build: reject the units whose own files have errors and rebuild
    # without them, until the rest builds (or nobody has errors of their own, and the rest is rejected together).
    verdicts: dict[str, Verdict] = {}
    remaining = dict(candidates)
    while remaining:
        vs, so, _ = static_verdicts(ctx, setup_info, analysis, {u: unit_files[u] for u in remaining}, remaining, lifted)
        culprits = [u for u in remaining if so is None and not any("the crate does not build with this unit" in r
                                                                    for r in vs[u].reasons)]
        if so is not None or not culprits or len(culprits) == len(remaining):
            verdicts.update(vs)
            if so is None:
                for v in vs.values():
                    v.accepted = False
            break
        for u in culprits:
            verdicts[u] = vs[u]
            revert_unit(ctx, commit, analysis, unit_files[u])
            del remaining[u]
    for uid, v in verdicts.items():
        if not v.accepted:
            revert_unit(ctx, commit, analysis, unit_files[uid])

    testable = [uid for uid, v in verdicts.items() if v.accepted]
    budget_runs = int(ctx.cfg["judge"]["bisect_max_test_runs"])
    runs = 0

    def run_with(included: list[str]) -> TestResult:
        nonlocal runs
        runs += 1
        for uid in testable:
            if uid in included:
                write_unit(ctx, candidates[uid]["files"])
            else:
                revert_unit(ctx, commit, analysis, unit_files[uid])
        regenerate_lib(ctx, analysis)
        built, errs = rust.build(ctx)
        if built is None:
            return TestResult(ok=False, tail="build failed: " + (errs[0]["rendered"][:800] if errs else ""))
        ctx.emit("judge_step", step="tests", detail=f"test run {runs}: {len(included)} of {len(testable)} candidate units")
        r = setup_mod.run_tests(ctx, setup_mod.build_overlay(ctx, {setup_info["so_path"]: built}))
        ctx.emit("judge_tests", units=len(included), ok=r.ok, passed=r.passed, failed=r.failed)
        return r

    if testable:
        good: list[str] = []
        bad: list[str] = []
        last: dict[str, TestResult] = {}

        def search(group: list[str]) -> None:
            if runs >= budget_runs:
                for uid in group:
                    last.setdefault(uid, TestResult(ok=False, tail="bisection budget exhausted"))
                bad.extend(group)
                return
            r = run_with(good + group)
            if r.no_worse_than(baseline):
                good.extend(group)
                return
            if len(group) == 1:
                last[group[0]] = r
                bad.extend(group)
                return
            mid = len(group) // 2
            search(group[:mid])
            search(group[mid:])

        search(testable)
        for uid in bad:
            r = last.get(uid)
            verdicts[uid].accepted = False
            verdicts[uid].reasons.append(
                f"tests regressed with this unit: passed {r.passed} (baseline {baseline.passed}), failed {r.failed}; "
                f"failing: {'; '.join(r.failing[:8])}" if r and r.failing else
                f"tests regressed with this unit: {r.tail[-1500:] if r else 'no result'}")
        for uid in good:
            verdicts[uid].tests = "ok"
        ctx.log(f"judge: layer {layer}: {len(good)} units passed tests, {len(bad)} failed, {runs} test runs")
        for uid in bad:
            revert_unit(ctx, commit, analysis, unit_files[uid])
        for uid in good:
            write_unit(ctx, candidates[uid]["files"])

    changed = integrity.verify(ctx.workdir, setup_info["protected"])
    if changed:
        for key in changed:
            ctx.git("checkout", commit, "--", key, check=False)
        for uid, v in verdicts.items():
            if v.accepted:
                v.accepted = False
                v.reasons.append(f"protected test files were modified: {changed[:5]}")
                revert_unit(ctx, commit, analysis, unit_files[uid])

    regenerate_lib(ctx, analysis)
    accepted_now = [uid for uid, v in verdicts.items() if v.accepted]
    if accepted_now:
        ctx.commit(f"migration-swarm: layer {layer}: accept {len(accepted_now)} units", "\n".join(sorted(accepted_now)))
    (ctx.run_dir / "judge").mkdir(exist_ok=True)
    (ctx.run_dir / "judge" / f"layer{layer}-{len(list((ctx.run_dir / 'judge').glob(f'layer{layer}-*')))}.json").write_text(
        json.dumps({uid: v.to_json() for uid, v in verdicts.items()}, indent=1))
    return verdicts


def check_tree(ctx: RunContext, setup_info: dict, analysis: dict, files: list[str]) -> str:
    """For the tail agent: build, scan, API parity of `files` (.py sources), then the tests. Short text verdict."""
    units = {f: [f] for f in files}
    cands = {f: {"files": {}, "degraded": False} for f in files}
    verdicts, so, unowned = static_verdicts(ctx, setup_info, analysis, units, cands, {})
    problems = [r for v in verdicts.values() for r in v.reasons]
    problems += [e["rendered"][:1500] for e in unowned[:10] if not any(e["rendered"][:200] in p for p in problems)]
    if so is None:
        return "BUILD FAILED:\n" + "\n\n".join(problems[:20])
    r = setup_mod.run_tests(ctx, setup_mod.build_overlay(ctx, {setup_info["so_path"]: so}))
    base = TestResult(**setup_info["baseline"])
    tests = (f"tests pass ({r.passed} passed, baseline {base.passed})" if r.no_worse_than(base) else
             f"TESTS REGRESSED: passed {r.passed} (baseline {base.passed}), failed {r.failed}; failing: "
             + "; ".join(r.failing[:8]) + ("\noutput tail: " + r.tail[-1500:] if not r.failing else ""))
    return ("PROBLEMS:\n" + "\n\n".join(problems[:20]) + "\n\n" if problems else "build, escapes and API: ok\n") + tests


def clear_dir(p: Path) -> None:
    if p.exists():
        shutil.rmtree(p)
