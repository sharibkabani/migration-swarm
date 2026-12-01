"""Dependency-driven scheduling: a unit starts when its own imports are done, not when a whole layer is."""

import asyncio
import json
import time

import pytest

from migration_swarm import migrations
from migration_swarm.core import graph
from tests.test_e2e import FakeChat
from tests.test_resume import _setup_run


@pytest.mark.docker
def test_unit_starts_when_its_imports_are_done_not_its_layer(tmp_path, monkeypatch):
    ctx = _setup_run(tmp_path, monkeypatch, "sched")
    ctx.cfg["schedule"] = "deps"
    real = FakeChat._generate

    def slow_cycle(self, messages, stop=None, run_manager=None, **kw):
        last = messages[-1].content
        if "// file: lib/a.js\n" in (last if isinstance(last, str) else "".join(b["text"] for b in last)):  # the a<->b cycle is slow; format.js doesn't import it
            time.sleep(8)
        return real(self, messages, stop, run_manager, **kw)

    monkeypatch.setattr(FakeChat, "_generate", slow_cycle)
    asyncio.run(graph.execute(ctx, migrations.load("js-to-ts")))
    ev = [json.loads(l) for l in (ctx.run_dir / "events.jsonl").read_text().splitlines()]
    t = lambda kind, unit: min(e["t"] for e in ev if e["kind"] == kind and e.get("unit") == unit)
    # format.js (imports constants only) starts before the slow cycle unit lib/a.js is resolved ...
    assert t("agent_start", "lib/format.js") < t("verdict", "lib/a.js")
    # ... and index.js (imports a and format) waits for both
    assert t("agent_start", "lib/index.js") > t("verdict", "lib/a.js")
    start = next(e for e in ev if e["kind"] == "unit_start" and e["unit"] == "lib/format.js")
    assert start["last_dependency"] == "lib/constants.js" and start["dependency_wait_s"] > 0
    report = json.loads((ctx.run_dir / "report.json").read_text())
    assert report["model_call_s_by_unit"]["lib/a.js"] >= 8
    assert report["complete"] and report["result"]["files_by_status"] == {"accepted": 5}


def test_optimistic_starts_dependents_at_once_and_reopens_what_a_later_acceptance_breaks(tmp_path):
    import types
    from migration_swarm.core import config
    from migration_swarm.core.budget import CostMeter
    from migration_swarm.core.context import RepoSpec, RunContext

    calls = []

    class FakeLLM:
        def model_for(self, role):
            return f"fake:{role}"

        async def complete(self, role, system, user, *, key, **_):
            calls.append((key, user))
            await asyncio.sleep(0.05 if key == "use.js" else 0.3)  # the dependency is slow
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model="fake:worker",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd, wd = tmp_path / "run", tmp_path / "work"
    rd.mkdir(); wd.mkdir()
    cfg = config.load(budget_usd=1.0, concurrency=4)
    assert cfg["schedule"] == "optimistic"
    ctx = RunContext("opt", "js-to-ts", rd, wd, str(wd), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(1.0, cfg["prices"]))
    ctx.llm = FakeLLM()
    judged = []

    def judge(_c, _s, _uf, cands, _a, _l):
        uid = next(iter(cands))
        judged.append(uid)
        # accepting the dependency breaks the already-accepted dependent once
        broke = uid == "dep.js" and judged.count("use.js") == 1
        return {uid: {"accepted": True, "reasons": [], "escapes": {},
                      "collateral": {"use.js": {"reasons": ["use.ts:1 TS2345: boom"], "files": {"use.ts": "old"}}}
                      if broke else {}}}

    pack = types.SimpleNamespace(
        ESCAPE_KEYS=[],
        analyze=lambda _c: {"files": ["dep.js", "use.js"], "edges": {"use.js": ["dep.js"], "dep.js": []},
                            "loc": {"dep.js": 1, "use.js": 1}, "total_loc": 2, "cycles": []},
        setup=lambda _c: {},
        worker_prompt=lambda _c, _s, fs, retry, _d: ("sys", json.dumps(retry)),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({f.replace(".js", ".ts"): "x" for f in exp}, [], []),
        judge=judge,
        finalize=lambda _c, _s: {},
    )
    asyncio.run(graph.execute(ctx, pack))
    assert judged[:2] == ["use.js", "dep.js"]          # the dependent did not wait for its import
    assert judged[2] == "use.js"                        # ... and was reopened after the import broke it
    retry = json.loads([u for k, u in calls if k == "use.js"][-1])
    assert retry["previous"] == {"use.ts": "old"} and "boom" in retry["reasons"][0]
    rep = json.loads((rd / "report.json").read_text())
    assert rep["result"]["files_by_status"] == {"accepted": 2}


def test_optimistic_repairs_a_unit_that_had_used_up_its_ladder(tmp_path):
    import types
    from migration_swarm.core import config
    from migration_swarm.core.budget import CostMeter
    from migration_swarm.core.context import RepoSpec, RunContext

    roles = []

    class FakeLLM:
        def model_for(self, role):
            return f"fake:{role}"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            if key == "use.js":
                roles.append(model_role)
            await asyncio.sleep(0.02 if key == "use.js" else 1.0)
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model=f"fake:{model_role}",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd, wd = tmp_path / "run", tmp_path / "work"
    rd.mkdir(); wd.mkdir()
    cfg = config.load(budget_usd=1.0, concurrency=4)
    n = cfg["retries_before_escalation"]
    ctx = RunContext("rep", "js-to-ts", rd, wd, str(wd), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(1.0, cfg["prices"]))
    ctx.llm = FakeLLM()
    seen = {"use.js": 0}

    def judge(_c, _s, _uf, cands, _a, _l):
        uid = next(iter(cands))
        if uid == "use.js":
            seen[uid] += 1
            return {uid: {"accepted": seen[uid] >= n + 3, "reasons": ["no"], "escapes": {}}}  # accepted on its last rung
        return {uid: {"accepted": True, "reasons": [], "escapes": {},
                      "collateral": {"use.js": {"reasons": ["use.ts:1 TS2345: boom"], "files": {"use.ts": "old"}}}}}

    pack = types.SimpleNamespace(
        ESCAPE_KEYS=[],
        analyze=lambda _c: {"files": ["dep.js", "use.js"], "edges": {"use.js": ["dep.js"], "dep.js": []},
                            "loc": {"dep.js": 1, "use.js": 1}, "total_loc": 2, "cycles": []},
        setup=lambda _c: {},
        worker_prompt=lambda _c, _s, fs, retry, _d: ("sys", json.dumps(retry)),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({f.replace(".js", ".ts"): "x" for f in exp}, [], []),
        judge=judge,
        finalize=lambda _c, _s: {},
    )
    asyncio.run(graph.execute(ctx, pack))
    assert roles[: n + 3] == ["worker"] * (n + 1) + ["escalation"] * 2
    assert roles[n + 3] == "escalation"   # the repair after dep.js broke it uses the escalation rung
    units = json.loads((rd / "units.json").read_text())
    assert units["use.js"]["repairs"] == 1 and units["use.js"]["status"] in ("accepted", "degraded")


def test_candidates_that_arrive_while_the_judge_is_busy_are_judged_in_one_batch(tmp_path):
    import types
    from migration_swarm.core import config
    from migration_swarm.core.budget import CostMeter
    from migration_swarm.core.context import RepoSpec, RunContext

    class FakeLLM:
        def model_for(self, role):
            return f"fake:{role}"

        async def complete(self, role, system, user, *, key, **_):
            await asyncio.sleep(0.01 if key == "a.js" else 0.05)  # a.js first; b, c, d arrive while it is judged
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model="fake:worker",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd, wd = tmp_path / "run", tmp_path / "work"
    rd.mkdir(); wd.mkdir()
    cfg = config.load(budget_usd=1.0, concurrency=8)
    ctx = RunContext("batch", "js-to-ts", rd, wd, str(wd), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(1.0, cfg["prices"]))
    ctx.llm = FakeLLM()
    batches = []

    def judge(_c, _s, _uf, cands, _a, _l):
        batches.append(sorted(cands))
        time.sleep(0.2)  # a slow judge (type-check + tests)
        return {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands}

    files = ["a.js", "b.js", "c.js", "d.js"]
    pack = types.SimpleNamespace(
        ESCAPE_KEYS=[], judge=judge, finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": files, "edges": {f: [] for f in files}, "loc": {f: 1 for f in files},
                            "total_loc": 4, "cycles": []},
        worker_prompt=lambda *a: ("sys", "u"),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({f.replace(".js", ".ts"): "x" for f in exp}, [], []))
    asyncio.run(graph.execute(ctx, pack))
    assert batches == [["a.js"], ["b.js", "c.js", "d.js"]]   # two judge rounds for four candidates
    rep = json.loads((rd / "report.json").read_text())
    assert rep["result"]["files_by_status"] == {"accepted": 4}


def test_a_broken_shared_file_is_repaired_by_the_steward(tmp_path):
    import types
    from migration_swarm.core import config
    from migration_swarm.core.budget import CostMeter
    from migration_swarm.core.context import RepoSpec, RunContext

    steward_calls = []

    class FakeLLM:
        backend = "plan"

        def model_for(self, role):
            return f"fake:{role}"

        async def complete(self, role, system, user, *, key, **_):
            if key == "__steward__":
                steward_calls.append(user)
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model="fake",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd = tmp_path / "run"
    rd.mkdir()
    cfg = config.load(budget_usd=1.0)
    ctx = RunContext("rep", "js-to-ts", rd, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(1.0, cfg["prices"]))
    ctx.llm = FakeLLM()
    pack = types.SimpleNamespace(
        ESCAPE_KEYS=[], finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": ["a.js"], "edges": {"a.js": []}, "loc": {"a.js": 1}, "total_loc": 1, "cycles": []},
        worker_prompt=lambda *a: ("sys", "u"),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({"a.ts": "x"}, [], []),
        judge=lambda c, s, uf, cands, acc, layer: {"a.js": {"accepted": True, "reasons": [], "escapes": {}, "collateral": {
            "shared.ts": {"reasons": ["shared.ts:3 TS2709: Cannot use namespace 'E' as a type."], "files": {}}}}},
        steward_prompt=lambda c, s, reqs, retry: ("sys", json.dumps(reqs)),
        apply_steward=lambda c, s, text: [])
    asyncio.run(graph.execute(ctx, pack))
    assert len(steward_calls) == 1
    req = json.loads(steward_calls[0])[0]
    assert req["name"] == "(repair)" and "TS2709" in req["reason"] and "shared.ts" in req["reason"]
