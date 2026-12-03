"""The eval harness continues an interrupted swarm run from its checkpoint instead of deleting and rerunning it
(a killed session once cost a run its spend), and counts only active time as wall time."""

import json
import types

from migration_swarm.core import evals, graph, runs
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext


def test_an_interrupted_swarm_run_is_resumed_not_rerun(tmp_path, monkeypatch):
    run_dir = tmp_path / "runs" / "yup" / "swarm" / "1"
    sw = run_dir / "swarm"
    sw.mkdir(parents=True)
    (sw / "checkpoints.sqlite").write_text("")      # left by the interrupted run
    (sw / "events.jsonl").write_text(json.dumps({"t": 100.0, "kind": "phase"}) + "\n"
                                     + json.dumps({"t": 400.0, "kind": "phase"}) + "\n")   # 300 s of active time
    (sw / "report.json").write_text(json.dumps({"stop_reason": None, "cost": {"spent_usd": 1.5, "tokens": {}},
                                                "result": {"files_by_status": {"accepted": 26}, "retries_per_unit": 1,
                                                           "escalation_rate": 0, "degraded_files": 0}}))
    cfg = {"budget_usd": 5.0, "prices": {}, "llm_backend": "api"}
    ctx = RunContext("swarm", "js-to-ts", sw, tmp_path / "work", "src", RepoSpec("node:22", "", "", "other", ["."], []),
                     cfg, CostMeter(5.0, {}))
    seen = {}
    monkeypatch.setattr(runs, "load", lambda run_id, base=None: seen.setdefault("load", (run_id, base)) and ctx)
    monkeypatch.setattr(runs, "create", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not start over")))

    async def execute(c, pack, *, resume=False, approve=None):
        seen["resume"] = resume

    monkeypatch.setattr(graph, "execute", execute)
    pack = types.SimpleNamespace(NAME="js-to-ts", evaluate=types.SimpleNamespace(spec_from_entry=lambda e: None))
    out = evals.swarm_system(8)({"pre_migration_sha": "abc"}, {}, tmp_path, run_dir, cfg, pack=pack)
    assert seen["load"] == ("swarm", run_dir) and seen["resume"] is True
    assert out.wall_s >= 300                                 # the active time before the interruption counts
    assert out.cost_usd == 1.5 and out.extra["files_by_status"] == {"accepted": 26}
