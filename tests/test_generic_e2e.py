"""generic pack end to end: "add type hints" on the 3-module Python fixture, LLM mocked, real tests in Docker.

The fake model returns each module with type hints. Its first attempt at pkg/calc.py changes behaviour (clamp
no longer rejects an empty range), which only the tests can catch: the judge must bisect it out, keep the other modules, and accept
the retry. The run must end with the suite matching the baseline.
"""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from migration_swarm import migrations
from migration_swarm.core import config, graph, runs
from migration_swarm.core.context import RepoSpec
from migration_swarm.core.llm import LLM
from tests.test_py_to_rust_e2e import FakeChat as _Base  # its _generate records into _Base.calls

FIXTURE = Path(__file__).parent / "fixtures" / "pyrepo"
TYPED = {
    "pkg/text.py": FIXTURE.joinpath("pkg/text.py").read_text().replace(
        "def shout(word, times=1):", "def shout(word: str, times: int = 1) -> str:"),
    "pkg/calc.py": FIXTURE.joinpath("pkg/calc.py").read_text().replace(
        "def clamp(value, low, high):", "def clamp(value: float, low: float, high: float) -> float:"),
    "pkg/report.py": FIXTURE.joinpath("pkg/report.py").read_text().replace(
        "def summary(word, score):", "def summary(word: str, score: float) -> str:"),
}


class FakeChat(_Base):
    def _answer(self, prompt: str) -> str:
        if "lead engineer planning a code migration" in prompt:
            return '{"global": "", "units": {}}'
        out = []
        for path in re.findall(r"^Migrate `([\w/.]+)` ->", prompt, re.M):
            body = TYPED.get(path) or (FIXTURE / path).read_text()  # __init__.py: nothing to type
            if path == "pkg/calc.py" and "previous attempt was rejected" not in prompt:
                body = body.replace("if low > high:", "if low > high + 100:")  # behaviour change
            out.append(f"```python\n# file: {path}\n{body}```")
        return "\n".join(out)


@pytest.mark.docker
def test_generic_migration_judged_by_the_repos_tests(tmp_path, monkeypatch):
    repo = tmp_path / "pyrepo"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("expected", "__pycache__"))
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo, check=True)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    cfg = config.load(budget_usd=1.0, concurrency=4, goal="Add type hints to every function signature.",
                      source_ext=[".py"])
    cfg["fixer"] = {**cfg["fixer"], "enabled": False}
    spec = RepoSpec(image="python:3.12-bookworm", install="python -m venv .venv && .venv/bin/pip install -q pytest==8.3.4",
                    test="PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests", test_runner="pytest",
                    source_dirs=["pkg"], test_paths=["tests/**"])
    ctx = runs.create(str(repo), "generic", spec, cfg, run_id="gen")
    _Base.calls = []
    ctx.llm = LLM(cfg, ctx.meter, ctx.run_id, ctx.migration, factory=lambda *a: FakeChat())
    asyncio.run(graph.execute(ctx, migrations.load("generic")))

    report = json.loads((ctx.run_dir / "report.json").read_text())
    by_path = {f["path"]: f for f in report["files"]}
    assert all(by_path[p]["status"] == "accepted" for p in TYPED), by_path
    assert by_path["pkg/calc.py"]["attempts"] == 2      # the behaviour change was caught by the tests and retried
    assert any("tests regressed with this file" in c for c in _Base.calls)  # ...with the reason fed back
    assert report["final"]["tests_match_baseline"] and report["final"]["protected_changed"] == []
    for path, body in TYPED.items():
        assert (ctx.workdir / path).read_text() == body
