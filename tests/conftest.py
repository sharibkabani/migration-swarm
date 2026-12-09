import shutil
import subprocess

import pytest


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    try:  # a hung Docker daemon must skip the Docker tests, not hang the whole session
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def pytest_collection_modifyitems(config, items):
    if _docker_ok():
        return
    skip = pytest.mark.skip(reason="docker not available")
    for item in items:
        if "docker" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_cross_run_lessons(monkeypatch, tmp_path):
    """Tests count model calls exactly and must not read or write the user's lessons files."""
    from migration_swarm.core import runs
    monkeypatch.setattr(runs, "HOME_DIR", tmp_path / "msw-home")
    from migration_swarm.core import lessons
    async def _skip(ctx, units, instructions=None):
        return None
    monkeypatch.setattr(lessons, "update", _skip)
