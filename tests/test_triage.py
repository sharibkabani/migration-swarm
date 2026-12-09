"""Triage: one strong-model call marks hard units (they start on the strong model) and writes guidance that every
worker prompt and the tail agent get."""

import asyncio
import json
import types

from migration_swarm.core import config, graph
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext
from migration_swarm.core.lessons import update as REAL_UPDATE  # captured before conftest stubs it


def test_parse_brief_drops_unknown_units_and_caps_hard_units():
    text = 'Plan:\n```json\n{"global": "use domhandler types", "units": {"a.js": {"hard": true, "notes": "base class"},' \
           ' "b.js": {"hard": true}, "zzz.js": {"hard": true}, "c.js": {"notes": "uses inherits"}}}\n```'
    b = graph.parse_brief(text, {"a.js", "b.js", "c.js"}, max_hard=1)
    assert b["global"] == "use domhandler types"
    assert b["units"] == {"a.js": {"hard": True, "notes": "base class"}, "b.js": {"hard": False, "notes": ""},
                          "c.js": {"hard": False, "notes": "uses inherits"}}
    assert graph.parse_brief("no json here", {"a.js"}, 1) is None


def test_triage_routes_hard_units_to_the_strong_model_and_briefs_every_worker(tmp_path):
    calls = []

    class FakeLLM:
        backend = "plan"  # no tail agent: keeps this test to triage and routing

        def model_for(self, role):
            return f"fake:{role}"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            calls.append((key, model_role or role, user))
            text = ('{"global": "Use the Node type from domhandler.", "units": {"big.js": {"hard": true, '
                    '"notes": "base class; type this via an interface"}}}' if key == "__triage__" else "")
            return types.SimpleNamespace(text=text, stop_reason="end_turn", cost_usd=0.0, model="fake",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd = tmp_path / "run"
    rd.mkdir()
    cfg = config.load(budget_usd=1.0, concurrency=1)
    ctx = RunContext("tri", "js-to-ts", rd, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(1.0, cfg["prices"]))
    ctx.llm = FakeLLM()
    files = ["small.js", "big.js"]
    pack = types.SimpleNamespace(
        DESCRIPTION="X -> Y", ESCAPE_KEYS=[], finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": files, "edges": {f: [] for f in files}, "loc": {f: 1 for f in files},
                            "total_loc": 2, "cycles": []},
        triage_context=lambda c, s, uf: "### big.js (900 lines; imported by 9 files)\n### small.js (3 lines)",
        worker_prompt=lambda *a: ("sys", ["stable source", "retry part"]),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({f.replace(".js", ".ts"): "x" for f in exp}, [], []),
        judge=lambda c, s, uf, cands, acc, layer: {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands})
    asyncio.run(graph.execute(ctx, pack))
    work = {k: (role, user) for k, role, user in calls if k != "__triage__"}
    assert calls[0][0] == "__triage__" and "big.js" in calls[0][2]
    assert work["big.js"][0] == "escalation" and work["small.js"][0] == "worker"   # routing (no tail agent here)
    assert calls[1][0] == "big.js"   # hard units take the first slots
    for k in ("big.js", "small.js"):  # every worker gets the global guidance, in the cached prefix
        assert work[k][1][0].startswith("Guidance from the lead engineer") and "domhandler" in work[k][1][0]
        assert work[k][1][0].endswith("stable source") and work[k][1][1] == "retry part"
    assert "base class" in work["big.js"][1][0] and "base class" not in work["small.js"][1][0]
    assert json.loads((rd / "brief.json").read_text())["units"]["big.js"]["hard"] is True


def test_hard_units_go_straight_to_the_tail_agent_or_get_two_strong_attempts_without_one():
    assert graph.ladder(0, 2, escalate=False, hard=True) is None          # no worker attempt: the tail agent
    assert graph.ladder(1, 2, escalate=True, hard=True) == ("escalation", True)
    assert graph.ladder(2, 2, escalate=True, hard=True) is None


def _lead_run(tmp_path, monkeypatch, lead_accepts: bool, hard=("core.js",)):
    from langchain_core.messages import AIMessage
    from migration_swarm.core import fixer
    from tests.test_fixer import Scripted

    order = []

    class FakeLLM:
        backend = "api"

        def model_for(self, role):
            return "anthropic:claude-haiku-5-5" if role == "worker" else "anthropic:claude-sonnet-5-5"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            text = (json.dumps({"global": "", "units": {u: {"hard": True, "notes": "base class"} for u in hard}})
                    if key == "__triage__" else "")
            return types.SimpleNamespace(text=text, stop_reason="end_turn", cost_usd=0.0, model="fake",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    monkeypatch.setattr(fixer.providers, "chat_model", lambda *a: Scripted(script=[AIMessage(content="done")]))
    rd = tmp_path / "run"
    rd.mkdir()
    cfg = config.load(budget_usd=3.0, concurrency=4)
    cfg["fixer"] = {**cfg["fixer"], "lead_hard": True}
    cfg["triage"] = {**cfg["triage"], "max_hard_share": 1.0}
    ctx = RunContext("lead", "js-to-ts", rd, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(3.0, cfg["prices"]))
    ctx.git = lambda *a, **k: "HEAD"
    ctx.llm = FakeLLM()
    files = ["core.js", "dep.js", "util.js"]

    def fix(c, s, uf, residue, units):
        order.append(("agent", tuple(residue)))
        return "sys", "task", [], lambda: ({u: {"files": {u.replace(".js", ".ts"): "agent draft"}} for u in residue}, {})

    def judge(c, s, uf, cands, acc, layer):
        order.append(("judge", tuple(sorted(cands))))
        return {u: {"accepted": layer != 99 or lead_accepts, "reasons": [] if lead_accepts else ["TS2339"], "escapes": {}}
                for u in cands}

    def prompt(c, s, fs, retry, degraded):
        order.append(("worker", fs[0], (retry or {}).get("previous")))
        return "sys", "u"

    pack = types.SimpleNamespace(
        DESCRIPTION="X -> Y", ESCAPE_KEYS=[], finalize=lambda _c, _s: {}, setup=lambda _c: {}, judge=judge, fixer=fix,
        analyze=lambda _c: {"files": files, "edges": {"dep.js": ["core.js"], "core.js": [], "util.js": []},
                            "loc": {f: 1 for f in files}, "total_loc": 3, "cycles": []},
        triage_context=lambda c, s, uf: "units", worker_prompt=prompt,
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({f.replace(".js", ".ts"): "w" for f in exp}, [], []))
    asyncio.run(graph.execute(ctx, pack))
    return order, json.loads((rd / "units.json").read_text())


def test_lead_converts_hard_units_before_any_worker_starts(tmp_path, monkeypatch):
    order, units = _lead_run(tmp_path, monkeypatch, lead_accepts=True)
    assert order[0] == ("agent", ("core.js",))                    # the lead runs first, on the hard unit only
    assert order[1] == ("judge", ("core.js",))
    workers = [o[1] for o in order if o[0] == "worker"]
    assert "core.js" not in workers and set(workers) == {"dep.js", "util.js"}   # accepted: no worker touches it
    assert units["core.js"]["status"] == "accepted" and units["core.js"]["model"] == "agent:lead"


def test_the_lead_takes_each_hard_unit_in_its_own_pass(tmp_path, monkeypatch):
    """One pass for all hard units spent its cap on the first and finished neither (sqlparse, 2026-12-08)."""
    order, units = _lead_run(tmp_path, monkeypatch, lead_accepts=True, hard=("core.js", "util.js"))
    agents = [o[1] for o in order if o[0] == "agent"]
    assert agents[:2] in ([("core.js",), ("util.js",)], [("util.js",), ("core.js",)])
    assert units["core.js"]["model"] == units["util.js"]["model"] == "agent:lead"


def test_a_hard_unit_the_lead_fails_goes_to_the_tail_agent_not_a_worker(tmp_path, monkeypatch):
    order, units = _lead_run(tmp_path, monkeypatch, lead_accepts=False)
    assert not [o for o in order if o[0] == "worker" and o[1] == "core.js"]     # never sent to a cheap worker
    agents = [o for o in order if o[0] == "agent"]
    assert agents[0] == ("agent", ("core.js",)) and ("agent", ("core.js",)) in agents[1:]   # lead, then tail agent
    assert units["core.js"]["status"] == "failed" and units["core.js"]["attempts"] == 1   # the tail agent's


def test_a_failed_triage_call_skips_triage_instead_of_ending_the_run(tmp_path):
    """An API error that outlives the SDK's retries in an optional step (triage here; contract, steward and replan
    the same way) is logged and skipped; before, it ended the run (inflection, 2026-12-08)."""
    done = []

    class FakeLLM:
        backend = "plan"

        def model_for(self, role):
            return f"fake:{role}"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            if key == "__triage__":
                raise RuntimeError("400 invalid_request_error")
            done.append(key)
            return types.SimpleNamespace(text="", stop_reason="end_turn", cost_usd=0.0, model="fake",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    rd = tmp_path / "run"
    rd.mkdir()
    cfg = config.load(budget_usd=1.0, concurrency=1)
    ctx = RunContext("tri", "js-to-ts", rd, tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(1.0, cfg["prices"]))
    ctx.llm = FakeLLM()
    pack = types.SimpleNamespace(
        DESCRIPTION="X -> Y", ESCAPE_KEYS=[], finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": ["a.js"], "edges": {"a.js": []}, "loc": {"a.js": 1}, "total_loc": 1, "cycles": []},
        triage_context=lambda c, s, uf: "### a.js",
        worker_prompt=lambda *a: ("sys", "user"),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({"a.ts": "x"}, [], []),
        judge=lambda c, s, uf, cands, acc, layer: {u: {"accepted": True, "reasons": [], "escapes": {}} for u in cands})
    asyncio.run(graph.execute(ctx, pack))
    assert done == ["a.js"]
    assert "triage: model call failed" in (rd / "run.log").read_text()


def test_lessons_evidence_groups_repeats_and_strips_line_numbers():
    from migration_swarm.core import lessons
    units = {"a": {"history": [{"reasons": ["a.rs:12:3 E0599: no method `downcast`"]}]},
             "b": {"history": [{"reasons": ["a.rs:40:1 E0599: no method `downcast`", "tests regressed"]}]}}
    ev = lessons.evidence(units)
    assert ev.splitlines()[0] == "- (2x) a.rs E0599: no method `downcast`" and "(1x) tests regressed" in ev


def test_lib_rs_does_not_call_register_on_a_draft_without_one():
    from migration_swarm.migrations.py_to_rust import rust
    lib = rust.lib_rs(["a", "b"], False, ["a"])
    assert "pub mod b;" in lib and "a::register" in lib and "b::register" not in lib


def test_shim_scan_allows_exception_classes_with_methods_but_not_other_logic():
    from migration_swarm.migrations.py_to_rust.rust import scan_shim
    src = '''"""Errors."""
from pkg.compat import with_str_method


class PkgError(ValueError):
    pass


@with_str_method
class ParseError(PkgError):
    def __init__(self, pos):
        super().__init__(pos)
        self.pos = pos

    def __str__(self):
        return "at %s" % self.pos


class Options(dict):
    """Empty subclass."""


def helper(x):
    return x + 1
'''
    counts, sites, problems = scan_shim(src)
    assert problems == [] and counts["py_eval"] == 0
    assert counts["py_logic_kept"] == 2 and [s["line"] for s in sites] == [23]  # only `helper`


def test_lessons_writer_sees_the_worker_instructions(tmp_path, monkeypatch):
    from migration_swarm.core import lessons, runs
    from migration_swarm.core.lessons import read
    seen = {}

    class LLM:
        async def complete(self, role, system, user, key):
            seen["system"] = system
            return types.SimpleNamespace(text="- Use `cast`, not `downcast`.")

    ctx = types.SimpleNamespace(migration="py-to-rust", llm=LLM(), log=lambda *_: None)
    units = {"a.py": {"history": [{"reasons": ["error[E0599]: no method named `downcast`"]}]}}
    asyncio.run(REAL_UPDATE(ctx, units, lambda: "7. Exception classes stay Python."))
    assert "7. Exception classes stay Python." in seen["system"] and "never contradict" in seen["system"]
    assert read("py-to-rust").startswith("- Use `cast`")
