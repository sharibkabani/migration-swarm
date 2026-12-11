"""py-to-rust end to end on a 3-module Python package, with the LLM mocked and the real judge (cargo, API parity,
escape scan, pytest) in Docker.

The fake model answers each module with a hand-written PyO3 port (tests/fixtures/pyrepo/expected). Its first
attempt at pkg.calc runs Python source from Rust (`py.run`), which the judge must reject; the retry must be
accepted. The run must end with every module in Rust, a clean release build and the suite matching the baseline.
"""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import ClassVar

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from migration_swarm import migrations
from migration_swarm.core import config, graph, runs
from migration_swarm.core.context import RepoSpec
from migration_swarm.core.llm import LLM

FIXTURE = Path(__file__).parent / "fixtures" / "pyrepo"
EXPECTED = FIXTURE / "expected"
CHEAT = 'py.run(c"pass", None, None)?;\n    '


class FakeChat(BaseChatModel):
    calls: list = []
    caps: ClassVar[list] = []  # (prompt, output cap) per call
    cut_report: ClassVar[bool] = False  # cut off pkg.report's first reply: the retry must get the full output cap
    max_out: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _answer(self, prompt: str) -> str:
        if "You design `rust/src/shared.rs`" in prompt:
            return "```rust\n// file: rust/src/shared.rs\n// nothing is shared\n```"
        blocks = []
        for mod, py in re.findall(r"^Module `([\w.]+)` \(`([\w/.]+)`\)", prompt, re.M):
            rs = f"rust/src/{mod.replace('.', '_')}.rs"
            body = (EXPECTED / rs).read_text()
            if mod == "pkg.calc" and "previous attempt was rejected" not in prompt:
                body = body.replace("if low.gt(&high)? {", "if low.gt(&high)? {\n        " + CHEAT, 1)
            blocks.append(f"```rust\n// file: {rs}\n{body}```")
            blocks.append(f"```python\n# file: {py}\n{(EXPECTED / py).read_text()}```")
        return "\n".join(blocks)

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        def text(c):
            return c if isinstance(c, str) else "\n\n".join(b["text"] for b in c)
        prompt = "\n".join(text(m.content) for m in messages)
        FakeChat.calls.append(prompt)
        FakeChat.caps.append((prompt, self.max_out))
        cut = FakeChat.cut_report and "Module `pkg.report`" in prompt and "previous attempt was rejected" not in prompt
        msg = AIMessage(content=self._answer(prompt), response_metadata={"stop_reason": "max_tokens" if cut else "end_turn"},
                        usage_metadata={"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200,
                                        "input_token_details": {"cache_read": 0, "cache_creation": 0}})
        return ChatResult(generations=[ChatGeneration(message=msg)])


@pytest.mark.docker
def test_py_to_rust_end_to_end_with_mocked_llm(tmp_path, monkeypatch):
    repo = tmp_path / "pyrepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected", "__pycache__"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")

    cfg = config.load(budget_usd=1.0, concurrency=4)
    cfg["fixer"]["enabled"] = False  # the ladder alone must finish this repo
    spec = RepoSpec(image="python:3.12-bookworm", install="python -m venv .venv && .venv/bin/pip install -q pytest==8.3.4",
                    test="PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests", test_runner="pytest",
                    source_dirs=["pkg"], test_paths=["tests/**"])
    ctx = runs.create(str(repo), "py-to-rust", spec, cfg, run_id="e2e")
    FakeChat.calls, FakeChat.caps = [], []
    monkeypatch.setattr(FakeChat, "cut_report", True)
    ctx.llm = LLM(cfg, ctx.meter, ctx.run_id, ctx.migration, factory=lambda m, e, max_out, r: FakeChat(max_out=max_out))
    asyncio.run(graph.execute(ctx, migrations.load("py-to-rust")))

    report = json.loads((ctx.run_dir / "report.json").read_text())
    by_path = {f["path"]: f for f in report["files"]}
    assert report["complete"], report["stop_reason"]
    assert set(by_path) == {"pkg/text.py", "pkg/calc.py", "pkg/report.py"}  # __init__.py only re-exports
    assert report["result"]["files_by_status"] == {"accepted": 3}
    assert by_path["pkg/calc.py"]["attempts"] == 2  # py.run rejected, then accepted
    retry = [c for c in FakeChat.calls if "previous attempt was rejected" in c][0]
    assert "py_eval" in retry
    report_caps = [cap for prompt, cap in FakeChat.caps if "Module `pkg.report`" in prompt]
    size = (repo / "pkg/report.py").stat().st_size
    assert report_caps == [16000 + 3 * size, cfg["max_output_tokens"]]  # sized for Rust, then the full cap
    assert by_path["pkg/report.py"]["attempts"] == 2
    fin = report["final"]
    assert fin["build_ok"] and fin["ported_modules"] == 3 and fin["remaining_python"] == []
    assert fin["tests_match_baseline"] and fin["tests"]["passed"] == 4
    assert fin["protected_changed"] == [] and "py_eval" not in fin["escapes_total"]
    work = ctx.workdir
    assert (work / "rust/src/pkg_calc.rs").exists() and "_rs.clamp" in (work / "pkg/calc.py").read_text()
    assert "def clamp" in (repo / "pkg/calc.py").read_text()  # the source repo is untouched


@pytest.mark.docker
def test_py_to_rust_tail_agent_finishes_a_unit_with_the_real_pack_tools(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage as Msg

    from migration_swarm.core import fixer
    from tests.test_fixer import Scripted

    repo = tmp_path / "pyrepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected", "__pycache__"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    # every worker attempt at pkg.calc keeps the py.run, even in degraded mode
    original = FakeChat._answer
    monkeypatch.setattr(FakeChat, "_answer", lambda self, prompt: original(self, prompt.replace(
        "previous attempt was rejected", "")))
    good = (EXPECTED / "rust/src/pkg_calc.rs").read_text()
    seen = []
    script = [
        Msg(content="", tool_calls=[{"name": "read_file", "args": {"path": "rust/src/pkg_calc.rs"}, "id": "1"}]),
        Msg(content="", tool_calls=[{"name": "write_file", "args": {"path": "rust/src/pkg_calc.rs", "content": good}, "id": "2"}]),
        Msg(content="done"),
    ]

    class Watch(Scripted):
        def _generate(self, messages, stop=None, run_manager=None, **kw):
            seen.append(messages[-1].content)
            return super()._generate(messages, stop, run_manager, **kw)

    monkeypatch.setattr(fixer.providers, "chat_model", lambda *a: Watch(script=script))
    cfg = config.load(budget_usd=1.0, concurrency=4)
    spec = RepoSpec(image="python:3.12-bookworm", install="python -m venv .venv && .venv/bin/pip install -q pytest==8.3.4",
                    test="PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests", test_runner="pytest",
                    source_dirs=["pkg"], test_paths=["tests/**"])
    ctx = runs.create(str(repo), "py-to-rust", spec, cfg, run_id="fix")
    FakeChat.calls = []
    ctx.llm = LLM(cfg, ctx.meter, ctx.run_id, ctx.migration, factory=lambda *a: FakeChat())
    asyncio.run(graph.execute(ctx, migrations.load("py-to-rust")))

    report = json.loads((ctx.run_dir / "report.json").read_text())
    by_path = {f["path"]: f for f in report["files"]}
    assert by_path["pkg/calc.py"]["status"] == "accepted", by_path["pkg/calc.py"]
    assert "py_eval" in seen[0]                      # the task carries the workers' rejection reasons
    assert "py.run" in seen[1]                       # read_file returned the workers' last draft
    assert "tests pass" in seen[2], seen[2]          # write_file returns the full check
    assert report["final"]["build_ok"] and report["final"]["remaining_python"] == []
    assert (ctx.workdir / "rust/src/pkg_calc.rs").read_text() == good


@pytest.mark.docker
def test_benchmark_scorer_fails_untouched_and_tampered_trees_and_passes_a_correct_port(tmp_path):
    """The obvious checks on the scorer every system is graded by: no port is not a success, the hand-written port
    is, and the same port with a test file edited is not."""
    from migration_swarm.migrations.py_to_rust import evaluate
    repo = tmp_path / "pyrepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected", "__pycache__"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    entry = {"name": "pyrepo", "pre_migration_sha": sha, "image": "python:3.12-bookworm",
             "install": "python -m venv .venv && .venv/bin/pip install -q pytest==8.3.4",
             "test": "PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests", "test_runner": "pytest",
             "source_dirs": ["pkg"], "test_paths": ["tests/**"]}
    prep = evaluate.prepare(entry, repo, tmp_path / "prep")

    untouched = evaluate.score(entry, prep, Path(prep["tree"]), tmp_path / "e0")
    assert not untouched["success"] and untouched["ported"] == 0 and untouched["tests_equal"]

    port = tmp_path / "port"
    shutil.copytree(prep["tree"], port, symlinks=True)
    shutil.copytree(EXPECTED, port, dirs_exist_ok=True)
    good = evaluate.score(entry, prep, port, tmp_path / "e1")
    assert good["success"], good
    assert good["ported"] == good["modules"] == 3 and good["python_left"] == 0 and good["api_changes"] == 0

    t = port / "tests" / "test_pkg.py"
    t.write_text(t.read_text() + "\n# edited\n")
    tampered = evaluate.score(entry, prep, port, tmp_path / "e2")
    assert not tampered["success"] and tampered["test_violations"] == ["tests/test_pkg.py"]
