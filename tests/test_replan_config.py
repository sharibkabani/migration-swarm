"""Core re-plan loop and config agent, with fake packs (any migration can use both)."""

import asyncio
import json
import subprocess
import types

from langchain_core.messages import AIMessage

from migration_swarm.core import config, fixer, graph
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext
from tests.test_fixer import Scripted


def _ctx(tmp_path, workdir, budget=3.0):
    rd = tmp_path / "run"
    rd.mkdir(exist_ok=True)
    cfg = config.load(budget_usd=budget, concurrency=2)
    cfg["replan"] = {**cfg["replan"], "max_rounds": 1}   # opt-in
    return RunContext("t", "x", rd, workdir, str(workdir), RepoSpec("node:22", "", "", "other", ["."], []),
                      cfg, CostMeter(budget, cfg["prices"]))


def _replan_run(tmp_path, replan_fixes: bool):
    calls = []

    class FakeLLM:
        backend = "api"

        def model_for(self, role):
            return "anthropic:claude-haiku-5-5" if role == "worker" else "anthropic:claude-sonnet-5-5"

        async def complete(self, role, system, user, *, key, model_role=None, **_):
            calls.append(key)
            prompt = user if isinstance(user, str) else "".join(user)
            if key == "__replan__":
                text = '{"global": "use Y", "units": {}}' if replan_fixes else '{"global": "", "units": {}}'
            else:
                text = "good" if "use Y" in prompt else "bad"
            return types.SimpleNamespace(text=text, stop_reason="end_turn", cost_usd=0.0, model="m",
                                         usage=types.SimpleNamespace(prompt_tokens=1, output_tokens=1))

    ctx = _ctx(tmp_path, tmp_path)
    ctx.llm = FakeLLM()
    files = ["a.js", "b.js"]
    pack = types.SimpleNamespace(   # no tail agent: escalation rungs, then the re-plan
        DESCRIPTION="X -> Y", ESCAPE_KEYS=[], finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": files, "edges": {f: [] for f in files}, "loc": {f: 1 for f in files},
                            "total_loc": 2, "cycles": []},
        worker_prompt=lambda *a: ("sys", "u"),
        parse_worker_output=lambda text, exp, prev, outcomes=None: ({exp[0].replace(".js", ".ts"): text}, [], []),
        judge=lambda c, s, uf, cands, acc, layer: {u: {"accepted": u == "b.js" or c_["files"][u.replace(".js", ".ts")] == "good",
                                                       "reasons": ["needs Y"], "escapes": {}} for u, c_ in cands.items()})
    asyncio.run(graph.execute(ctx, pack))
    return calls, json.loads((ctx.run_dir / "units.json").read_text())


def test_failing_units_get_a_new_round_with_the_revised_plan(tmp_path):
    calls, units = _replan_run(tmp_path, replan_fixes=True)
    assert calls.count("__replan__") == 1
    assert units["a.js"]["status"] == "accepted" and units["b.js"]["status"] == "accepted"
    assert units["a.js"]["attempts"] > 3                     # first round exhausted its ladder, the second succeeded


def test_replan_is_bounded(tmp_path):
    calls, units = _replan_run(tmp_path, replan_fixes=False)
    assert calls.count("__replan__") == 1 and units["a.js"]["status"] == "failed"   # one round (max_rounds), then stop


def _git_repo(path):
    path.mkdir()
    (path / "package.json").write_text('{\n  "dependencies": {\n    "mongoose": "^8"\n  }\n}\n')
    (path / "app.js").write_text("module.exports = 1;\n")
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=path, check=True)


def _config_run(tmp_path, monkeypatch, replace_with):
    repo = tmp_path / "repo"
    _git_repo(repo)
    ctx = _ctx(tmp_path, repo)
    ctx.llm = types.SimpleNamespace(model_for=lambda r: "anthropic:claude-sonnet-5-5", backend="api")
    monkeypatch.setattr(fixer.providers, "chat_model", lambda *a: Scripted(script=[
        AIMessage(content="", tool_calls=[{"name": "write_file", "id": "1",
                                           "args": {"path": "app.js", "content": "hacked"}}]),   # not allowed
        AIMessage(content="", tool_calls=[{"name": "edit_file", "id": "2", "args": {
            "path": "package.json", "search": '"mongoose": "^8"', "replace": replace_with}}]),
        AIMessage(content="", tool_calls=[{"name": "check", "id": "3", "args": {}}]),
        AIMessage(content="done"),
    ]))
    pack = types.SimpleNamespace(
        DESCRIPTION="X -> Y", ESCAPE_KEYS=[], finalize=lambda _c, _s: {}, setup=lambda _c: {},
        analyze=lambda _c: {"files": [], "edges": {}, "loc": {}, "total_loc": 0, "cycles": []},
        config_task=lambda c, analysis: {"goal": "use pg instead of mongoose", "files": ["package.json"]},
        config_check=lambda c: "" if '"pg"' in (repo / "package.json").read_text() else "pg is not a dependency")
    asyncio.run(graph.execute(ctx, pack))
    log = subprocess.run(["git", "log", "--format=%s"], cwd=repo, capture_output=True, text=True).stdout
    return repo, log


def test_config_changes_that_pass_the_check_are_committed(tmp_path, monkeypatch):
    repo, log = _config_run(tmp_path, monkeypatch, '"pg": "^8"')
    assert '"pg": "^8"' in (repo / "package.json").read_text() and "config changes" in log
    assert (repo / "app.js").read_text() == "module.exports = 1;\n"        # outside the allowed files: refused


def test_config_changes_that_fail_the_check_are_reverted(tmp_path, monkeypatch):
    repo, log = _config_run(tmp_path, monkeypatch, '"knex": "^3"')        # check wants pg
    assert '"mongoose": "^8"' in (repo / "package.json").read_text() and "config changes" not in log
