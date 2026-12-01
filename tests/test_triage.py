"""Triage: one strong-model call marks hard units (they start on the strong model) and writes guidance that every
worker prompt and the tail agent get."""

import asyncio
import json
import types

from migration_swarm.core import config, graph
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext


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


def test_hard_ladder_is_one_cheap_attempt_then_the_tail_agent_or_two_strong_attempts_without_one():
    assert graph.ladder(0, 2, escalate=False, hard=True) == ("worker", False)
    assert graph.ladder(1, 2, escalate=False, hard=True) is None          # then the tail agent
    assert graph.ladder(1, 2, escalate=True, hard=True) == ("escalation", True)
    assert graph.ladder(2, 2, escalate=True, hard=True) is None
