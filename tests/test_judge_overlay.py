"""The judge's test runs must see every migrated file that is in the tree, whatever its unit's status. A unit
reopened after acceptance keeps its committed .ts (and no .js) until its retry is judged; on yup (2026-12-03)
leaving it out of the test overlay made every test run crash with "Cannot find module './mixed'"."""

from pathlib import Path

from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext
import importlib

judge_mod = importlib.import_module("migration_swarm.migrations.js_to_ts.judge")  # the package's `judge` is its hook
setup_step = importlib.import_module("migration_swarm.migrations.js_to_ts.setup_step")
Result = judge_mod.TestResult  # not named Test*: pytest would try to collect it


def test_test_overlay_uses_every_migrated_file_in_the_tree(tmp_path, monkeypatch):
    wd, rd = tmp_path / "work", tmp_path / "run"
    (wd / "lib").mkdir(parents=True)
    (rd / "emit" / "lib").mkdir(parents=True)
    (wd / "lib" / "mixed.ts").write_text("export const m = 1;\n")      # accepted earlier, now reopened (pending)
    (wd / "lib" / "util.js").write_text("module.exports = 1;\n")       # never migrated
    for f in ("mixed.js", "dep.js"):
        (rd / "emit" / "lib" / f).write_text("// emitted\n")
    cfg = {"degraded_lifts": [], "judge": {"bisect_max_test_runs": 4}, "escape_budgets": {}}
    ctx = RunContext("r", "js-to-ts", rd, wd, str(wd), RepoSpec("node:22", "", "", "other", ["lib"], []), cfg, CostMeter(1.0, {}))
    ctx.commit = lambda *a, **k: True
    ctx.git = lambda *a, **k: ""
    seen = {}
    monkeypatch.setattr(judge_mod, "revert_unit", lambda *a: None)
    monkeypatch.setattr(judge_mod, "static_verdicts",
                        lambda c, s, units, cands, lifted: ({u: judge_mod.Verdict(accepted=True) for u in cands}, []))
    monkeypatch.setattr(judge_mod, "_original_source", lambda c, commit, js: Path("/orig") / js)
    monkeypatch.setattr(setup_step, "build_overlay", lambda c, files: seen.update(files) or "overlay")
    monkeypatch.setattr(setup_step, "run_tests", lambda c, overlay: Result(ok=True, passed=3))
    monkeypatch.setattr(judge_mod.integrity, "verify", lambda *a: [])
    unit_files = {"lib/mixed.js": ["lib/mixed.js"], "lib/dep.js": ["lib/dep.js"], "lib/util.js": ["lib/util.js"]}
    judge_mod.judge_round(ctx, setup_info={"setup_commit": "abc", "baseline": {"ok": True, "passed": 3}, "protected": {}},
                          unit_files=unit_files, candidates={"lib/dep.js": {"files": {"lib/dep.ts": "export {};\n"}}},
                          accepted_units=[], layer=0)   # mixed.js is NOT in accepted_units: it was reopened
    assert seen["lib/mixed.js"] == rd / "emit" / "lib" / "mixed.js"   # its committed .ts is used, not missing
    assert seen["lib/dep.js"] == rd / "emit" / "lib" / "dep.js"
    assert "lib/util.js" not in seen                                   # untouched JS stays as it is


def test_a_candidate_that_breaks_a_protected_hub_is_rejected_instead_of_reopening_it(tmp_path, monkeypatch):
    """On yup the lead typed mixed.js first; small files accepted later changed their exported types, broke it, and
    it was reopened and lost. A unit triage marked hard is protected: the candidate that breaks it is rejected
    with the errors it caused, so its worker adapts."""
    wd, rd = tmp_path / "work", tmp_path / "run"
    (wd / "lib").mkdir(parents=True)
    (rd / "emit" / "lib").mkdir(parents=True)
    (wd / "lib" / "hub.ts").write_text("export const h = 1;\n")
    cfg = {"degraded_lifts": [], "judge": {"bisect_max_test_runs": 4}, "escape_budgets": {}}
    ctx = RunContext("r", "js-to-ts", rd, wd, str(wd), RepoSpec("node:22", "", "", "other", ["lib"], []), cfg, CostMeter(1.0, {}))
    commits, reverted = [], []
    ctx.commit = lambda *a, **k: commits.append(a) or True
    ctx.git = lambda *a, **k: ""
    monkeypatch.setattr(judge_mod, "revert_unit", lambda c, commit, fs: reverted.append(tuple(fs)))
    hub_error = {"file": "lib/hub.ts", "line": 3, "col": 1, "code": 2345, "message": "Argument of type 'X' is not assignable"}
    monkeypatch.setattr(judge_mod, "static_verdicts",
                        lambda c, s, units, cands, lifted: ({u: judge_mod.Verdict(accepted=True) for u in cands}, [hub_error]))
    monkeypatch.setattr(judge_mod, "_original_source", lambda c, commit, js: Path("/orig") / js)
    monkeypatch.setattr(setup_step, "build_overlay", lambda c, files: "overlay")
    monkeypatch.setattr(setup_step, "run_tests", lambda c, overlay: Result(ok=True, passed=3))
    monkeypatch.setattr(judge_mod.integrity, "verify", lambda *a: [])
    unit_files = {"lib/hub.js": ["lib/hub.js"], "lib/leaf.js": ["lib/leaf.js"]}
    setup = {"setup_commit": "abc", "baseline": {"ok": True, "passed": 3}, "protected": {},
             "brief": {"units": {"lib/hub.js": {"hard": True}}}}
    v = judge_mod.judge_round(ctx, setup_info=setup, unit_files=unit_files,
                              candidates={"lib/leaf.js": {"files": {"lib/leaf.ts": "export {};\n"}}},
                              accepted_units=["lib/hub.js"], layer=0)["lib/leaf.js"]
    assert not v.accepted and "lib/hub.ts:3" in " ".join(v.reasons) and "lib/hub.js" in " ".join(v.reasons)
    assert ("lib/leaf.js",) in reverted and not commits and v.collateral == {}
    # an unprotected hub keeps the old behaviour: the candidate is accepted and the broken unit is reported
    setup["brief"] = {"units": {}}
    v = judge_mod.judge_round(ctx, setup_info=setup, unit_files=unit_files,
                              candidates={"lib/leaf.js": {"files": {"lib/leaf.ts": "export {};\n"}}},
                              accepted_units=["lib/hub.js"], layer=0)["lib/leaf.js"]
    assert v.accepted and "lib/hub.js" in v.collateral
