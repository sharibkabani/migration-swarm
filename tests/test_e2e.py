"""End-to-end run on a 5-file JS repo (with an import cycle) with the LLM mocked.

The fake model answers each file with a hand-written TypeScript version, except that the first
attempt for lib/format.js uses `any`. The judge must reject it, the retry must be accepted, and the
run must finish with strict tsc clean, allowJs off, tests matching the baseline, and a report.
"""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from migration_swarm import migrations
from migration_swarm.core import config, graph, runs
from migration_swarm.core.context import RepoSpec
from migration_swarm.core.llm import LLM

FIXTURE = Path(__file__).parent / "fixtures" / "tinyrepo"


class FakeChat(BaseChatModel):
    calls: list = []

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _answer(self, prompt: str) -> str:
        targets = re.findall(r"^// file: (lib/[\w.]+\.js)$", prompt, re.M)
        blocks = []
        for js in targets:
            ts = js[:-3] + ".ts"
            body = (FIXTURE / "expected" / ts).read_text()
            if js == "lib/format.js" and "REJECTED" not in prompt:
                body = body.replace("items: readonly string[]", "items: any")
            blocks.append(f"```ts\n// file: {ts}\n{body}```")
        if "lib/constants.js" in targets:
            blocks.append('```json\n{"shared_type_requests": [{"name": "Separator", "definition": "export type Separator = string;", "reason": "test"}]}\n```')
        if not targets and ("shared TypeScript type file" in prompt  # steward
                            or "You design the shared TypeScript types" in prompt):  # up-front contract
            path = re.search(r"// file: (\S+)", prompt).group(1)
            blocks.append(f"```ts\n// file: {path}\nexport type Separator = string;\n```")
        return "\n".join(blocks)

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        system = messages[0].content[0]["text"] if isinstance(messages[0].content, list) else messages[0].content
        last = messages[-1].content
        prompt = system + "\n" + (last if isinstance(last, str) else "\n\n".join(b["text"] for b in last))
        FakeChat.calls.append(prompt)
        msg = AIMessage(content=self._answer(prompt), response_metadata={"stop_reason": "end_turn"},
                        usage_metadata={"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
                                        "input_token_details": {"cache_read": 0, "cache_creation": 0}})
        return ChatResult(generations=[ChatGeneration(message=msg)])


@pytest.mark.docker
def test_end_to_end_with_mocked_llm(tmp_path, monkeypatch):
    repo = tmp_path / "tinyrepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")

    cfg = config.load(budget_usd=1.0, concurrency=4)
    cfg["js_to_ts"] = {"install_types": False}  # no network in this test
    spec = RepoSpec(image="node:22-bookworm", install="mkdir -p node_modules", test="node --test",
                    test_runner="node-test", source_dirs=["lib"], test_paths=["test"])
    ctx = runs.create(str(repo), "js-to-ts", spec, cfg, run_id="e2e")
    FakeChat.calls = []
    ctx.llm = LLM(cfg, ctx.meter, ctx.run_id, ctx.migration, factory=lambda *a: FakeChat())
    pack = migrations.load("js-to-ts")

    asyncio.run(graph.execute(ctx, pack))

    report = json.loads((ctx.run_dir / "report.json").read_text())
    by_path = {f["path"]: f for f in report["files"]}
    assert report["complete"], report["stop_reason"]
    assert report["result"]["files_by_status"] == {"accepted": 5}
    assert by_path["lib/format.js"]["attempts"] == 2          # rejected for `any`, then accepted
    assert by_path["lib/a.js"]["cyclic_unit"] and by_path["lib/a.js"]["unit"] == by_path["lib/b.js"]["unit"]
    assert all(by_path[f]["attempts"] == 1 for f in ("lib/constants.js", "lib/a.js", "lib/b.js", "lib/index.js"))
    assert report["result"]["escapes"]["explicit_any"] == 0
    fin = report["final"]
    assert fin["tsc_errors"] == 0 and fin["allow_js"] is False and fin["remaining_js"] == []
    assert fin["tests_match_baseline"] and fin["tests"]["passed"] == 3
    assert fin["protected_changed"] == []
    # contract + triage + 4 units' first attempts (the cycle is one unit) + 1 retry + 1 steward call, all metered
    assert report["cost"]["calls"] == len(FakeChat.calls) == 8
    assert "lead engineer planning a code migration" in FakeChat.calls[1] and "### lib/index.js" in FakeChat.calls[1]
    assert "declarations of: lib/constants.js" in FakeChat.calls[0]  # contract first, from every module
    assert report["cost"]["spent_usd"] > 0
    assert any("Compiler-inferred starting draft" in prompt and "// file: lib/format.ts" in prompt
               for prompt in FakeChat.calls)
    # the retry prompt carried the exact rejection reason
    retry = [c for c in FakeChat.calls if "REJECTED" in c][0]
    assert "explicit_any = 1 (allowed 0)" in retry
    # the work is on a branch in the run's clone; the source repo is untouched
    work = ctx.workdir
    assert (work / "lib" / "format.ts").exists() and not (work / "lib" / "format.js").exists()
    assert (work / "lib" / "__msw_shared_types__.ts").read_text().strip() == "export type Separator = string;"
    assert (repo / "lib" / "format.js").exists() and not (repo / "lib" / "format.ts").exists()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
    assert branch == "migration-swarm/e2e"
    assert (ctx.run_dir / "report.md").exists()


@pytest.mark.docker
def test_residue_fixer_finishes_a_unit_the_swarm_failed_with_the_real_pack_tools(tmp_path, monkeypatch):
    from migration_swarm.core import fixer
    from tests.test_fixer import Scripted

    repo = tmp_path / "tinyrepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    # the swarm never gets format.js right: every worker attempt has a type error (even degraded ones fail)
    original = FakeChat._answer
    monkeypatch.setattr(FakeChat, "_answer", lambda self, prompt: re.sub(
        r"items: (readonly string\[\]|any)", "items: number", original(self, prompt)))
    good = (FIXTURE / "expected" / "lib" / "format.ts").read_text()
    seen = []
    script = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "lib/format.ts"}, "id": "1"}]),
        AIMessage(content="", tool_calls=[{"name": "write_file", "args": {"path": "lib/format.ts", "content": good}, "id": "2"}]),
        AIMessage(content="", tool_calls=[{"name": "check", "args": {}, "id": "3"}]),
        # the agent may also edit an already-accepted file; it is judged together with the residue
        AIMessage(content="", tool_calls=[{"name": "edit_file", "args": {
            "path": "lib/constants.ts", "search": "export = {", "replace": "export = { // tuned by the agent\n "}, "id": "4"}]),
        AIMessage(content="done"),
    ]

    class Watch(Scripted):
        def _generate(self, messages, stop=None, run_manager=None, **kw):
            seen.append(messages[-1].content)
            return super()._generate(messages, stop, run_manager, **kw)

    monkeypatch.setattr(fixer.providers, "chat_model", lambda *a: Watch(script=script))

    cfg = config.load(budget_usd=1.0, concurrency=4)
    cfg["js_to_ts"] = {"install_types": False}
    spec = RepoSpec(image="node:22-bookworm", install="mkdir -p node_modules", test="node --test",
                    test_runner="node-test", source_dirs=["lib"], test_paths=["test"])
    ctx = runs.create(str(repo), "js-to-ts", spec, cfg, run_id="fix")
    FakeChat.calls = []
    ctx.llm = LLM(cfg, ctx.meter, ctx.run_id, ctx.migration, factory=lambda *a: FakeChat())
    asyncio.run(graph.execute(ctx, migrations.load("js-to-ts")))

    report = json.loads((ctx.run_dir / "report.json").read_text())
    by_path = {f["path"]: f for f in report["files"]}
    assert by_path["lib/format.js"]["status"] == "accepted", by_path["lib/format.js"]
    assert "rejected for" in seen[0]                    # the task carries the workers' rejection reasons
    assert "items: number" in seen[1]                   # read_file returned the workers' last draft
    assert seen[2].startswith("written. check(): all static checks pass; tests pass")  # edits return the check
    assert seen[3].startswith("all static checks pass; tests pass")  # static checks in Docker, then the tests
    assert report["final"]["tsc_errors"] == 0 and report["final"]["remaining_js"] == []
    assert (ctx.workdir / "lib" / "format.ts").read_text() == good
    assert "tuned by the agent" in (ctx.workdir / "lib" / "constants.ts").read_text()
    assert by_path["lib/constants.js"]["status"] == "accepted"
