"""The real judge on old-style prototype classes (constructor function + `this instanceof` guard + prototype
object + inherits()), the pattern behind most failures on yup. A scripted model returns a chosen TypeScript
version of each file; nothing is mocked in the judge (strict tsc, escape scan, emitted-JS drift, the repo's
tests in Docker)."""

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

FIXTURE = Path(__file__).parent / "fixtures" / "protorepo"
GOOD = {f"lib/{n}.ts": (FIXTURE / "expected" / "lib" / f"{n}.ts").read_text() for n in ("inherits", "base", "num")}


class Scripted(BaseChatModel):
    answers: dict

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        last = messages[-1].content
        prompt = last if isinstance(last, str) else "\n\n".join(b["text"] for b in last)
        blocks = [f"```ts\n// file: {js[:-3]}.ts\n{self.answers[js[:-3] + '.ts']}```"
                  for js in re.findall(r"^// file: (lib/\w+\.js)$", prompt, re.M)]
        msg = AIMessage(content="\n".join(blocks), response_metadata={"stop_reason": "end_turn"},
                        usage_metadata={"input_tokens": 10, "output_tokens": 10, "total_tokens": 20})
        return ChatResult(generations=[ChatGeneration(message=msg)])


def run_with(tmp_path, monkeypatch, answers):
    repo = tmp_path / "protorepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    cfg = config.load(budget_usd=1.0, concurrency=4)
    cfg["js_to_ts"] = {"install_types": False, "infer_from_usage": False}
    cfg["fixer"] = {**cfg["fixer"], "enabled": False}   # judge only: no tail agent
    spec = RepoSpec("node:22-bookworm", "mkdir -p node_modules", "node --test", "node-test", ["lib"], ["test"])
    ctx = runs.create(str(repo), "js-to-ts", spec, cfg, run_id="proto")
    ctx.llm = LLM(cfg, ctx.meter, ctx.run_id, ctx.migration, factory=lambda *a: Scripted(answers=answers))
    asyncio.run(graph.execute(ctx, migrations.load("js-to-ts")))
    report = json.loads((ctx.run_dir / "report.json").read_text())
    units = json.loads((ctx.run_dir / "units.json").read_text())
    return report, units


@pytest.mark.docker
def test_interface_and_this_parameters_pass_the_real_judge(tmp_path, monkeypatch):
    report, _ = run_with(tmp_path, monkeypatch, GOOD)
    assert report["result"]["files_by_status"] == {"accepted": 3}
    fin = report["final"]
    assert fin["tsc_errors"] == 0 and fin["tests_match_baseline"] and fin["tests"]["passed"] == 3


@pytest.mark.docker
def test_class_rewrite_and_incomplete_interface_are_rejected(tmp_path, monkeypatch):
    as_class = """'use strict';
class Base {
  name: string;
  tests: Array<(value: unknown) => boolean>;
  constructor(name: string) {
    this.name = name;
    this.tests = [];
  }
  add(fn: (value: unknown) => boolean): this {
    this.tests.push(fn);
    return this;
  }
  run(value: unknown): boolean {
    return this.tests.every((t) => t(value));
  }
}
export = Base;
"""
    missing_member = GOOD["lib/num.ts"].replace("interface Num extends Base {\n  min(m: number): this;\n}",
                                                "interface Num {\n  min(m: number): this;\n}")
    report, units = run_with(tmp_path, monkeypatch, {**GOOD, "lib/base.ts": as_class, "lib/num.ts": missing_member})
    base = " ".join(units["lib/base.js"]["history"][0]["reasons"])
    num = " ".join(units["lib/num.js"]["history"][0]["reasons"])
    assert "runtime code changed" in base                     # a class emits different JavaScript
    assert "TS2339" in num and "'add'" in num                 # this.add is not on the incomplete interface
    assert units["lib/inherits.js"]["status"] == "accepted"
