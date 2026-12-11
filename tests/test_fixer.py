"""Core residue fixer: a tool-using agent finishes failed units; its drafts are judged like any candidate."""

import asyncio
import json
import types

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from migration_swarm.core import config, fixer
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext


class Scripted(BaseChatModel):
    script: list

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kw):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        msg = self.script.pop(0)
        msg.usage_metadata = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_fixer_runs_pack_tools_meters_spend_and_judges_the_drafts(tmp_path):
    cfg = config.load(budget_usd=2.0)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "HEAD"
    ctx.llm = types.SimpleNamespace(model_for=lambda role: "anthropic:claude-sonnet-5-5", backend="api")
    drafts, judged = {}, {}

    def write_file(path: str, content: str) -> str:
        """Write a draft."""
        drafts[path] = content
        return "ok"

    def check() -> str:
        """Check drafts."""
        return "all static checks pass" if drafts else "nothing written"

    pack = types.SimpleNamespace(
        fixer=lambda c, s, uf, residue, units: ("sys", "fix " + ", ".join(residue), [write_file, check],
                                                lambda: ({u: {"files": dict(drafts)} for u in residue}, {})),
        judge=lambda c, s, uf, cands, acc, layer: judged.update(cands) or
                                                   {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands})
    chat = Scripted(script=[
        AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "a.ts", "content": "x"}, "id": "1"}]),
        AIMessage(content="", tool_calls=[{"name": "check", "args": {}, "id": "2"}]),
        AIMessage(content="done"),
    ])
    out = asyncio.run(fixer.run(ctx, pack, {}, {"a.js": ["a.js"]}, ["a.js"], {}, [], chat=chat))
    assert out == {"a.js": {"accepted": True, "reasons": [], "escapes": {}, "files": {"a.ts": "x"}}}
    assert judged == {"a.js": {"files": {"a.ts": "x"}}}
    assert ctx.meter.calls == 3 and ctx.meter.spent_usd > 0


def test_fixer_skips_when_budget_is_nearly_spent(tmp_path):
    cfg = config.load(budget_usd=0.2)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(0.2, cfg["prices"]))
    ctx.llm = types.SimpleNamespace(model_for=lambda role: "x", backend="api")
    pack = types.SimpleNamespace(fixer=lambda *a: (_ for _ in ()).throw(AssertionError("should not run")))
    assert asyncio.run(fixer.run(ctx, pack, {}, {}, ["a.js"], {}, [], chat=object())) == {}


def test_fixer_rolls_back_everything_when_an_accepted_unit_regresses(tmp_path):
    cfg = config.load(budget_usd=2.0)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    git = []
    ctx.git = lambda *a, **k: git.append(a) or "abc123"
    ctx.llm = types.SimpleNamespace(model_for=lambda role: "anthropic:claude-sonnet-5-5", backend="api")
    rounds = []

    def judge(c, s, uf, cands, acc, layer):
        rounds.append((sorted(cands), sorted(acc)))
        return {u: {"accepted": u != "ok.js", "reasons": [], "escapes": {}} for u in cands}  # the edit broke ok.js

    pack = types.SimpleNamespace(
        fixer=lambda *a: ("sys", "task", [], lambda: ({"bad.js": {"files": {}}, "ok.js": {"files": {}}}, {})),
        judge=judge)
    out = asyncio.run(fixer.run(ctx, pack, {}, {"bad.js": ["bad.js"]}, ["bad.js"], {}, ["ok.js", "other.js"],
                                chat=Scripted(script=[AIMessage(content="done")])))
    assert rounds[0] == (["bad.js", "ok.js"], ["other.js"])     # all changes judged together first
    assert ("reset", "-q", "--hard", "abc123") in git            # then everything is rolled back ...
    assert rounds[1] == (["bad.js"], ["ok.js", "other.js"])      # ... and the residue judged alone
    assert list(out) == ["bad.js"]


def test_parallel_tool_calls_run_one_at_a_time_and_a_crash_still_judges_drafts(tmp_path):
    import time
    cfg = config.load(budget_usd=2.0)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "HEAD"
    ctx.llm = types.SimpleNamespace(model_for=lambda role: "anthropic:claude-sonnet-5-5", backend="api")
    active, overlaps, drafts = [], [], {}

    def edit(path: str) -> str:
        """Edit."""
        active.append(1)
        overlaps.append(len(active) > 1)
        time.sleep(0.05)
        drafts[path] = "x"
        active.pop()
        return "ok"

    pack = types.SimpleNamespace(
        fixer=lambda *a: ("sys", "task", [edit], lambda: ({"a.js": {"files": dict(drafts)}}, {})),
        judge=lambda c, s, uf, cands, acc, layer: {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands})
    chat = Scripted(script=[
        AIMessage(content="", tool_calls=[{"name": "edit", "args": {"path": p}, "id": p} for p in ("a", "b", "c")]),
        # the next model call fails: the drafts made so far must still be judged
    ])
    out = asyncio.run(fixer.run(ctx, pack, {}, {"a.js": ["a.js"]}, ["a.js"], {}, [], chat=chat))
    assert len(overlaps) == 3 and not any(overlaps)
    assert out == {"a.js": {"accepted": True, "reasons": [], "escapes": {}, "files": {"a": "x", "b": "x", "c": "x"}}}
    assert (tmp_path / "fixer_error.txt").exists()


def test_cheap_agent_then_strong_agent_which_starts_from_the_cheap_agents_draft(tmp_path, monkeypatch):
    from migration_swarm.core import graph

    class FakeLLM:
        backend = "api"

        def model_for(self, role):  # real model names: agent steps are priced
            return "anthropic:claude-haiku-5-5" if role == "worker" else "anthropic:claude-sonnet-5-5"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model="fake",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd = tmp_path / "run"
    rd.mkdir()
    cfg = config.load(budget_usd=2.0)
    cfg["fixer"]["agents"] = ["worker", "escalation"]  # the optional cheap-agent-first ladder
    ctx = RunContext("ladder", "js-to-ts", rd, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "HEAD"
    ctx.llm = FakeLLM()
    monkeypatch.setattr(fixer.providers, "chat_model", lambda *a: Scripted(script=[AIMessage(content="done")]))
    starts, worker_rungs = [], []

    def fix(c, s, uf, residue, units):
        last = next((h["output_files"] for h in reversed(units["a.js"]["history"]) if h.get("output_files")), None)
        starts.append(last)
        out = {"a.ts": "cheap" if len(starts) == 1 else "strong"}
        return "sys", "task", [], lambda: ({"a.js": {"files": out}}, {})

    def judge(c, s, uf, cands, acc, layer):
        files = cands["a.js"]["files"]
        if layer != 99:
            worker_rungs.append(cands["a.js"].get("degraded"))
        return {"a.js": {"accepted": files == {"a.ts": "strong"}, "reasons": ["nope"], "escapes": {}}}

    pack = types.SimpleNamespace(
        ESCAPE_KEYS=[], fixer=fix, judge=judge, finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": ["a.js"], "edges": {"a.js": []}, "loc": {"a.js": 1}, "total_loc": 1, "cycles": []},
        worker_prompt=lambda *a: ("sys", "u"),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({"a.ts": "w"}, [], []))
    asyncio.run(graph.execute(ctx, pack))
    n = cfg["retries_before_escalation"]
    assert worker_rungs == [False] * n + [True]          # no one-shot escalation; the last worker rung is degraded
    assert starts == [{"a.ts": "w"}, {"a.ts": "cheap"}]   # the strong agent starts from the cheap agent's draft
    units = json.loads((rd / "units.json").read_text())
    assert units["a.js"]["status"] == "accepted" and units["a.js"]["model"] == "agent:escalation"


def test_on_the_plan_backend_the_agent_runs_through_the_agent_sdk(tmp_path, monkeypatch):
    from migration_swarm.core import plan_llm
    from migration_swarm.core.budget import Usage

    cfg = config.load(budget_usd=2.0)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "HEAD"
    async def no_wait():
        return None

    ctx.llm = types.SimpleNamespace(model_for=lambda role: "anthropic:claude-sonnet-5-5", backend="plan",
                                    wait_for_plan=no_wait, note_plan_limit=lambda e: None)
    drafts = {}

    def write_file(path: str, content: str) -> str:
        """Write a draft."""
        drafts[path] = content
        return "ok"

    async def fake_plan_agent(model, effort, system, task, tools, *, max_turns, max_usd, on_step=None, on_event=None):
        assert effort == "low" and "guidance" in task and max_usd <= 1.5
        tools[0](path="a.ts", content="x")
        on_step(1, "write_file")
        return 1, Usage(input_tokens=1000, output_tokens=100), "success"

    monkeypatch.setattr(plan_llm, "plan_agent", fake_plan_agent)
    pack = types.SimpleNamespace(
        fixer=lambda *a: ("sys", "task", [write_file], lambda: ({"a.js": {"files": dict(drafts)}}, {})),
        judge=lambda c, s, uf, cands, acc, layer: {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands})
    out = asyncio.run(fixer.run(ctx, pack, {}, {"a.js": ["a.js"]}, ["a.js"], {}, [], guidance="guidance"))
    assert out["a.js"]["accepted"] and out["a.js"]["files"] == {"a.ts": "x"}
    assert ctx.meter.calls == 1 and ctx.meter.spent_usd > 0
    assert json.loads((tmp_path / "agent_steps.jsonl").read_text().splitlines()[0])["calls"] == "write_file"


def test_a_failed_polish_rolls_back_and_never_reverts_the_degraded_unit(tmp_path):
    cfg = config.load(budget_usd=2.0)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    git = []
    ctx.git = lambda *a, **k: git.append(a) or "abc"
    ctx.llm = types.SimpleNamespace(model_for=lambda role: "anthropic:claude-sonnet-5-5", backend="api")
    rounds = []
    pack = types.SimpleNamespace(
        fixer=lambda *a: ("sys", "task", [], lambda: ({"d.js": {"files": {}}}, {})),
        judge=lambda c, s, uf, cands, acc, layer: rounds.append(sorted(cands)) or
        {u: {"accepted": False, "reasons": ["still 3 casts over"], "escapes": {}} for u in cands})
    out = asyncio.run(fixer.run(ctx, pack, {}, {"d.js": ["d.js"]}, ["d.js"], {}, ["d.js"],
                                chat=Scripted(script=[AIMessage(content="done")]), keep=frozenset({"d.js"})))
    assert ("reset", "-q", "--hard", "abc") in git and rounds == [["d.js"]] and out == {}


@pytest.mark.parametrize(("dependencies", "expected_order"), [([], ["a.js", "b.js"]), (["b.js"], ["b.js", "a.js"])])
def test_polish_tightens_degraded_units_one_at_a_time_and_keeps_each_success(
        tmp_path, monkeypatch, dependencies, expected_order):
    from migration_swarm.core import graph

    class FakeLLM:
        backend = "api"

        def model_for(self, role):  # real model names: agent steps are priced
            return "anthropic:claude-haiku-5-5" if role == "worker" else "anthropic:claude-sonnet-5-5"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model="fake",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd = tmp_path / "run"
    rd.mkdir()
    cfg = config.load(budget_usd=3.0)
    cfg["fixer"] = {**cfg["fixer"], "polish_degraded": True}   # opt-in
    ctx = RunContext("pol", "js-to-ts", rd, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(3.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "HEAD"
    ctx.llm = FakeLLM()
    monkeypatch.setattr(fixer.providers, "chat_model", lambda *a: Scripted(script=[AIMessage(content="done")]))
    polished = []

    def judge(c, s, uf, cands, acc, layer):
        out = {}
        for u, cand in cands.items():
            if layer != 99:   # workers: only the degraded (last) attempt is accepted
                out[u] = {"accepted": bool(cand.get("degraded")), "reasons": [] if cand.get("degraded") else ["casts"],
                          "escapes": {"as_cast": 9 if u == "a.js" else 20}}
            else:             # polish: a.js gets within budget, b.js does not
                polished.append(u)
                out[u] = {"accepted": u == "a.js", "reasons": [] if u == "a.js" else ["still over"], "escapes": {"as_cast": 3}}
        return out

    files = ["a.js", "b.js"]
    pack = types.SimpleNamespace(
        ESCAPE_KEYS=[], judge=judge, finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": files, "edges": {"a.js": dependencies, "b.js": []}, "loc": {f: 1 for f in files},
                            "total_loc": 2, "cycles": []},
        worker_prompt=lambda *a: ("sys", "u"),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({f.replace(".js", ".ts"): "x" for f in exp}, [], []),
        fixer=lambda c, s, uf, residue, units: ("sys", "task", [], lambda: ({u: {"files": {}} for u in residue}, {})))
    asyncio.run(graph.execute(ctx, pack))
    assert polished == expected_order
    units = json.loads((rd / "units.json").read_text())
    assert units["a.js"]["status"] == "accepted" and units["a.js"]["model"] == "agent:polish"
    assert units["b.js"]["status"] == "degraded"


def test_plan_limit_pauses_the_agent_then_continues_or_stops_cleanly(tmp_path, monkeypatch):
    import time
    import pytest
    from migration_swarm.core import llm as llm_mod, plan_llm
    from migration_swarm.core.budget import Usage
    from migration_swarm.core.llm import LLM

    async def no_sleep(_):
        return None

    monkeypatch.setattr(llm_mod.asyncio, "sleep", no_sleep)

    def make(max_wait):
        cfg = config.load(budget_usd=2.0, llm_backend="plan", plan={"max_wait_s": max_wait, "poll_s": 1})
        ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                         cfg, CostMeter(2.0, cfg["prices"]))
        ctx.git = lambda *a, **k: "HEAD"
        ctx.llm = LLM(cfg, ctx.meter, "r", "js-to-ts", plan_caller=lambda *a, **k: None)
        return ctx

    calls = []

    async def limited_then_ok(model, effort, system, task, tools, *, max_turns, max_usd, on_step=None, on_event=None):
        calls.append(1)
        if len(calls) == 1:
            raise plan_llm.PlanRateLimited(time.time(), "five_hour")
        on_step(1, "write_file")
        return 1, Usage(input_tokens=100, output_tokens=10), "success"

    monkeypatch.setattr(plan_llm, "plan_agent", limited_then_ok)
    pack = types.SimpleNamespace(
        fixer=lambda *a: ("sys", "task", [], lambda: ({"a.js": {"files": {"a.ts": "x"}}}, {})),
        judge=lambda c, s, uf, cands, acc, layer: {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands})
    ctx = make(max_wait=6 * 3600)
    out = asyncio.run(fixer.run(ctx, pack, {}, {"a.js": ["a.js"]}, ["a.js"], {}, []))
    assert len(calls) == 2 and out["a.js"]["accepted"] and ctx.llm.paused_s > 0   # paused, then continued

    calls.clear()
    with pytest.raises(plan_llm.PlanLimitReached):   # past plan.max_wait_s: a clean stop the core turns into "plan_limit"
        asyncio.run(fixer.run(make(max_wait=0), pack, {}, {"a.js": ["a.js"]}, ["a.js"], {}, []))


def test_only_the_regressed_changes_are_dropped_when_the_rest_still_passes(tmp_path):
    cfg = config.load(budget_usd=2.0)
    ctx = RunContext("fx", "js-to-ts", tmp_path, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(2.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "abc"
    ctx.llm = types.SimpleNamespace(model_for=lambda role: "anthropic:claude-sonnet-5-5", backend="api")
    rounds = []

    def judge(c, s, uf, cands, acc, layer):
        rounds.append(sorted(cands))
        # the agent's change to helper.js breaks it; its changes to res.js and util.js are fine without it
        return {u: {"accepted": u != "helper.js", "reasons": [], "escapes": {}} for u in cands}

    pack = types.SimpleNamespace(
        fixer=lambda *a: ("sys", "task", [], lambda: ({u: {"files": {}} for u in ("res.js", "helper.js", "util.js")}, {})),
        judge=judge)
    out = asyncio.run(fixer.run(ctx, pack, {}, {"res.js": ["res.js"]}, ["res.js"], {}, ["helper.js", "util.js"],
                                chat=Scripted(script=[AIMessage(content="done")])))
    assert rounds == [["helper.js", "res.js", "util.js"], ["res.js", "util.js"]]   # no third, residue-only round
    assert out["res.js"]["accepted"] and out["util.js"]["accepted"] and "helper.js" not in out
