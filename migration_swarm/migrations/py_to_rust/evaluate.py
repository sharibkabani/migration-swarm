"""py-to-rust benchmark: one prepared tree per repo, one scorer for every system (swarm, Claude Code).

prepare  clones the pinned commit and runs the pack's deterministic setup (venv, baseline tests, the public API, the
         empty crate, crate downloads). No model calls. Systems that start from this tree (Claude Code) get the same
         starting point the swarm builds for itself; its time is added to their wall clock so both include it.
score    on a finished tree: regenerate lib.rs, release build, the unchanged test suite with the extension in place,
         the public API of every module against the original, and the escape scan of every shim and .rs.
         A module counts as ported when its .rs exists and its shim and .rs are within the escape budgets.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

from migration_swarm.core import claude_code, config as config_mod, integrity, runs
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext
from migration_swarm.core.evals import SystemOutput
from migration_swarm.core.sandbox import Mount
from migration_swarm.core.testresults import TestResult
from migration_swarm.migrations.py_to_rust import analyzer, prompts, rust, setup_step
# not `import judge`: the package's judge() hook shadows the module
from migration_swarm.migrations.py_to_rust.judge import api_reasons, regenerate_lib, rs_for

HERE = Path(__file__).parent
ENGINE = HERE.parents[2]  # the directory holding the migration_swarm package (mounted for the agent's self-check)

def spec_from_entry(entry: dict) -> RepoSpec:
    return RepoSpec(entry["image"], entry["install"], entry["test"], entry["test_runner"], entry["source_dirs"],
                    entry.get("test_paths", []))


def _ctx(run_dir: Path, tree: Path, entry: dict) -> RunContext:
    cfg = config_mod.load()
    run_dir.mkdir(parents=True, exist_ok=True)
    return RunContext("eval", "py-to-rust", run_dir, tree, "", spec_from_entry(entry), cfg, CostMeter(0, cfg["prices"]))


def prepare(entry: dict, clone_src: Path, prep_dir: Path) -> dict:
    done = prep_dir / "prep.json"
    if done.exists():
        return json.loads(done.read_text())
    if prep_dir.exists():
        shutil.rmtree(prep_dir)
    prep_dir.mkdir(parents=True)
    start = time.monotonic()
    ctx = runs.create(str(clone_src), "py-to-rust", spec_from_entry(entry), config_mod.load(), run_id="setup",
                      ref=entry["pre_migration_sha"], base=prep_dir, fixtures=entry.get("fixtures_from"))
    analysis = analyzer.analyze(ctx)
    info = setup_step.setup(ctx, analysis)
    prep = {"prep_dir": str(prep_dir), "tree": str(ctx.workdir), "analysis": analysis, "setup": info,
            "total_loc": analysis["total_loc"], "setup_s": round(time.monotonic() - start, 1)}
    done.write_text(json.dumps(prep, indent=1))
    return prep


def score(entry: dict, prep: dict, tree: Path, eval_dir: Path) -> dict:
    a, info = prep["analysis"], prep["setup"]
    ctx = _ctx(eval_dir, tree, entry)
    budgets = ctx.cfg["escape_budgets"]
    regenerate_lib(ctx, a)
    so, errors = rust.build(ctx, release=True)
    overlay = setup_step.build_overlay(ctx, {info["so_path"]: so}, name="eval_overlay") if so else None
    tests = setup_step.run_tests(ctx, overlay) if so else TestResult(ok=False, tail="release build failed")
    baseline = TestResult(**info["baseline"])
    modules = {f: a["modules"][f] for f in a["files"]}
    api = setup_step.python_api(ctx, list(modules.values()), info["import_roots"], overlay) if so else {}
    per_module = {}
    for f, mod in modules.items():
        shim = rust.scan_shim((tree / f).read_text())[0] if (tree / f).exists() else {"py_logic_kept": 0}
        rs = tree / rs_for(a, f)
        rs_scan = rust.scan_rust(rs.read_text(), a["packages"])[0] if rs.exists() else {}
        counts = {k: shim.get(k, 0) + rs_scan.get(k, 0) for k in rust.ESCAPE_KEYS}
        over = [k for k, n in counts.items() if n > (0 if k in ("py_eval", "unsafe") else budgets.get(k, 0))]
        api_problems = api_reasons(info["api"].get(mod, {}), api.get(mod, {"__error__": "build failed"}))
        per_module[f] = {"ported": rs.exists() and not over, "rust": rs.exists(), "over_budget": over,
                         "escapes": counts, "api": api_problems}
    changed = integrity.verify(tree, info["protected"])
    n = max(len(per_module), 1)
    ported = sum(m["ported"] for m in per_module.values())
    api_changes = sum(bool(m["api"]) for m in per_module.values())
    tests_equal = so is not None and tests.no_worse_than(baseline)
    m = {"success": tests_equal and not changed and api_changes == 0 and ported == len(per_module),
         "tests_equal": tests_equal, "build_ok": so is not None, "ported_share": round(ported / n, 4),
         "ported": ported, "modules": len(per_module),
         "python_left": sum(m["escapes"]["py_logic_kept"] for m in per_module.values()),
         "api_changes": api_changes, "test_violations": changed, "tests": tests.to_json(),
         "baseline_passed": baseline.passed, "build_errors": [e["rendered"][:500] for e in errors[:5]],
         "escapes": {k: sum(m["escapes"][k] for m in per_module.values()) for k in rust.ESCAPE_KEYS},
         "per_module": per_module}
    (eval_dir / "score.json").write_text(json.dumps(m, indent=1))
    return m


def flatten(m: dict, prep: dict) -> dict:
    flat = {k: m[k] for k in ("success", "tests_equal", "build_ok", "ported_share", "ported", "modules",
                              "python_left", "api_changes", "baseline_passed")}
    flat["test_violations"] = len(m["test_violations"])
    flat["tests_passed"] = m["tests"]["passed"]
    for k, n in m["escapes"].items():
        flat[f"esc_{k}"] = n
    return flat


TASK = """You are porting the Python package `{package}` in /work to Rust. Work autonomously until the job is done: nobody will answer questions, and nothing you write to the user is read.

Every module listed below moves into the PyO3 {pyo3} extension crate at `rust/` (Rust {rust}, edition 2021). The crate, its Cargo.toml and its dependencies are already set up (builds run offline). Each .py file becomes a thin shim that re-exports its Rust module, so the package's import paths, public API and unchanged test suite still work. The built extension is `{package}/{lib}.abi3.so`.

{rules}

Modules to port ({n}):
{files}

Check your work with `python3 /opt/msw-run/check.py`. It regenerates lib.rs, builds the crate, runs the unchanged test suite ({baseline} tests pass on the original), compares every module's public API with the original and scans every shim and .rs for escapes against the budgets. That is exactly what you are scored on, with a release build. Run it often, and before you stop make sure it reports no problems, or that you cannot fix the rest. Never edit the tests. Your budget is ${budget}."""


FINISH = """

Cheap parallel workers already made a first pass: {done} of the {n} modules are ported and pass the checks. Start by running the self-check: it lists what is left (modules not ported yet, Python left in shims, API changes, test failures). Finish those. Edit an already-ported module only when a fix needs it."""


def _claude(entry: dict, prep: dict, tree: Path, run_dir: Path, cfg: dict, extra: str = "") -> SystemOutput:
    a, info = prep["analysis"], prep["setup"]
    bundle = run_dir / "msw-run"
    bundle.mkdir(parents=True, exist_ok=True)
    shutil.copy(HERE / "claude_check.py", bundle / "check.py")
    (bundle / "check.json").write_text(json.dumps({
        "analysis": a, "baseline": info["baseline"], "api": info["api"], "so_path": info["so_path"],
        "import_roots": info["import_roots"], "test": entry["test"], "budgets": cfg["escape_budgets"]}))
    rules = prompts.WORKER_SYSTEM.split("For each module", 1)[1]
    task = TASK.format(package=info["package"], pyo3=rust.PYO3, rust=rust.TOOLCHAIN_VERSION, lib=rust.LIB,
                       rules="For each module" + rules.format(package=info["package"], lib=rust.LIB, pyo3=rust.PYO3,
                                                              rust=rust.TOOLCHAIN_VERSION),
                       n=len(a["files"]), files="\n".join(f"- {f} ({a['loc'][f]} lines)" for f in a["files"]),
                       baseline=info["baseline"]["passed"], budget=cfg["budget_usd"]) + extra
    return claude_code.run(tree, rust.image(), task, run_dir, cfg, bundle=bundle,
                           mounts=[Mount(ENGINE / "migration_swarm", "/opt/msw-engine/migration_swarm")],
                           env={"CARGO_NET_OFFLINE": "true"})


def run_claude(entry: dict, prep: dict, clone_src: Path, run_dir: Path, cfg: dict) -> SystemOutput:
    """One Claude Code agent ports the whole package, from the prepared tree."""
    tree = run_dir / "tree"
    if tree.exists():
        shutil.rmtree(tree)
    subprocess.run(["cp", "-cR", prep["tree"], str(tree)], check=True)  # APFS clone: instant, .venv included
    out = _claude(entry, prep, tree, run_dir, cfg)
    out.wall_s += prep["setup_s"]
    return out


def run_swarm_cc(entry: dict, prep: dict, clone_src: Path, run_dir: Path, cfg: dict, pack=None) -> SystemOutput:
    """Haiku workers port every module in parallel (one shot plus retries with the judge's reasons), then one
    Claude Code agent finishes what they left, on the same tree."""
    from migration_swarm.core.evals import swarm_system
    # One Haiku attempt per module: a retry waits for a build and a test run, and on jmespath (12-11) three
    # attempts took longer than Claude Code's whole port. What one attempt cannot do goes to Claude Code.
    c = {**cfg, "retries_before_escalation": 0, "effort": {**cfg["effort"], "worker": "none"}, "triage": {**(cfg.get("triage") or {}), "enabled": False},
         "fixer": {**(cfg.get("fixer") or {}), "agents": [], "lead_hard": False, "polish_degraded": False}}
    first = swarm_system(8)(entry, prep, clone_src, run_dir, c, pack=pack)
    tree = first.final_tree
    m = score(entry, prep, tree, run_dir / "first-pass")
    left = m["modules"] - m["ported"]
    if m["success"]:
        return first
    remaining = max(cfg["budget_usd"] - (first.cost_usd or 0), 0.5)
    out = _claude(entry, prep, tree, run_dir / "finish", {**cfg, "budget_usd": remaining},
                  FINISH.format(done=m["ported"], n=m["modules"]))
    tokens = {k: (first.tokens or {}).get(k, 0) + (out.tokens or {}).get(k, 0) for k in ("input", "output")}
    return SystemOutput(tree, first.wall_s + out.wall_s, (first.cost_usd or 0) + (out.cost_usd or 0), tokens,
                        {**{f"first_{k}": v for k, v in first.extra.items()}, **out.extra,
                         "first_pass_ported": m["ported"], "first_pass_left": left,
                         "first_pass_cost": first.cost_usd, "first_pass_wall_s": round(first.wall_s, 1)},
                        error=out.error)
