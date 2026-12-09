"""setup (py-to-rust): install, baseline tests, the crate skeleton, crate fetch and build, the original API, and the
gate (the suite still passes with the empty extension in place)."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from migration_swarm.core import integrity, sandbox
from migration_swarm.core.context import RunContext
from migration_swarm.core.testresults import TestResult, parse
from migration_swarm.migrations.py_to_rust import rust
from migration_swarm.migrations.py_to_rust.analyzer import TEST_RE

EXCLUDES = [".venv/", f"{rust.CRATE}/target/", f"*/{rust.LIB}.abi3.so", f"{rust.LIB}.abi3.so"]


class SetupFailed(Exception):
    pass


def so_path(analysis: dict) -> str:
    return f"{analysis['package_dir']}/{rust.LIB}.abi3.so"


def build_overlay(ctx: RunContext, files: dict[str, Path], name: str = "overlay") -> Path:
    """Files to lay over the ephemeral test copy, in a new directory each time: deleting and re-creating one path
    right before `docker run` sometimes mounted the deleted directory on OrbStack ("cp: cannot stat
    '/overlay/.'"). Older overlays of the same name are removed first."""
    root = ctx.run_dir / "overlays"
    root.mkdir(exist_ok=True)
    for old in root.glob(f"{name}-*"):
        shutil.rmtree(old, ignore_errors=True)
    overlay = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=root))
    for rel, src in files.items():
        dest = overlay / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    return overlay


def run_tests(ctx: RunContext, overlay: Path | None) -> TestResult:
    timeout = int((ctx.cfg.get("judge") or {}).get("test_timeout_s", 3600))
    names = " -rfE" if ctx.repo.test_runner == "pytest" else ""  # list failing tests by name
    res = sandbox.run(ctx.workdir, ctx.repo.image, ctx.repo.test + names, network=False, ephemeral=True,
                      overlay=overlay, timeout_s=timeout)
    return parse(ctx.repo.test_runner, res.output, res.ok, res.duration_s)


def python_api(ctx: RunContext, modules: list[str], roots: list[str], overlay: Path | None,
               defined_only: bool = False) -> dict:
    py = ".venv/bin/python" if (ctx.workdir / ".venv/bin/python").exists() else "python"
    path = ":".join(roots)
    cmd = (f"PYTHONPATH={path} {py} /opt/msw-api/api_list.py " + ("--defined-only " if defined_only else "")
           + " ".join(modules))
    r = sandbox.run(ctx.workdir, ctx.repo.image, cmd, ephemeral=True, overlay=overlay, timeout_s=600,
                    mounts=[sandbox.Mount(rust.TOOLCHAIN, "/opt/msw-api")])
    line = next((ln for ln in r.output.splitlines() if ln.startswith("MSW_API ")), None)
    if line is None:
        raise RuntimeError(f"listing the API failed:\n{r.output[-2000:]}")
    return json.loads(line[len("MSW_API "):])


def setup(ctx: RunContext, analysis: dict) -> dict:
    wd = ctx.workdir
    if not analysis["package_dir"]:
        raise SetupFailed(f"one top-level package under one import root is supported; found packages "
                          f"{analysis['packages']} under {analysis['import_roots']}")
    exclude = wd / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    have = exclude.read_text() if exclude.exists() else ""
    exclude.write_text(have + "".join(f"{e}\n" for e in EXCLUDES if e not in have.splitlines()))

    sandbox.ensure_cache_volume()
    if not (wd / ".venv").exists():
        r = sandbox.run(wd, ctx.repo.image, ctx.repo.install, network=True, timeout_s=1800)
        if not r.ok:
            raise SetupFailed(f"install failed:\n{r.output[-3000:]}")
    baseline = run_tests(ctx, None)
    ctx.log(f"setup: baseline ok={baseline.ok} passed={baseline.passed} failed={baseline.failed} skipped={baseline.skipped}")
    if not baseline.ok or not baseline.passed:
        raise SetupFailed(f"the test suite does not pass on the untouched repo: {baseline.tail[-1500:]}")

    roots = analysis["import_roots"]
    modules = [analysis["modules"][f] for f in analysis["files"]]
    api = python_api(ctx, modules, roots, None, defined_only=True)
    broken = {m: v["__error__"] for m, v in api.items() if "__error__" in v}
    if broken:
        raise SetupFailed(f"modules fail to import on the untouched repo: {broken}")

    rust.image()
    rust.write_crate(wd)
    rust.fetch(ctx)
    so, errors = rust.build(ctx)
    if so is None:
        raise SetupFailed("the empty crate does not build: " + errors[0]["rendered"][:2000])
    gate = run_tests(ctx, build_overlay(ctx, {so_path(analysis): so}))
    ctx.log(f"setup: gate ok={gate.ok} passed={gate.passed} failed={gate.failed}")
    if not gate.no_worse_than(baseline):
        raise SetupFailed(f"tests differ from baseline with the extension in place: {gate.tail[-1500:]}")

    protected = integrity.snapshot(wd, ctx.repo.test_paths, regex=TEST_RE)
    ctx.commit("migration-swarm: setup (Rust crate skeleton)")
    return {"setup_commit": ctx.git("rev-parse", "HEAD"), "baseline": baseline.to_json(), "protected": protected,
            "api": api, "so_path": so_path(analysis), "import_roots": roots, "package": analysis["packages"][0]}
