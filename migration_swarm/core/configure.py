"""Config agent (core, optional pack hooks `config_task` and `config_check`): migrations often need changes outside
the source units, such as dependencies, build or test config, infrastructure files and env templates. The pack
describes that work as a goal plus the files the agent may change. The core runs one strong-model agent with
narrow file tools and the pack's check. The changes are committed only if the check passes, and reverted if not.

Pack hooks:
  config_task(ctx, analysis) -> {"goal": str, "files": [glob, ...], "notes": str} | None   (None: nothing to do)
  config_check(ctx) -> str    problems found ("" = fine); may install dependencies or build in the sandbox
"""

from __future__ import annotations

import fnmatch

from migration_swarm.core.context import RunContext

SYSTEM = """You make the configuration, dependency and infrastructure changes a code migration needs, before the source code itself is migrated by other agents. Change only the files you are allowed to change, keep every change minimal and necessary for the goal, and never touch tests or source code.

Tools: read_file(path, start, end) reads any repository file (numbered lines); write_file(path, content) and edit_file(path, search, replace) change an allowed file; check() runs the migration's checks on your changes. Stop when check() reports no problems. If the goal needs nothing, change nothing and stop."""


def file_tools(ctx: RunContext, allowed: list[str], check) -> tuple[list, set[str]]:
    """Read anywhere in the repo; write only paths matching `allowed` (globs, repo-relative). Returns the tools and
    the set of paths changed so far (filled in as the agent works)."""
    root = ctx.workdir.resolve()
    changed: set[str] = set()

    def resolve(path: str):
        p = (ctx.workdir / path).resolve()
        return p if p.is_relative_to(root) else None

    def may_write(path: str) -> bool:
        return resolve(path) is not None and any(fnmatch.fnmatch(path, g) for g in allowed)

    def read_file(path: str, start: int = 1, end: int | None = None) -> str:
        """Numbered lines start..end (1-based, inclusive) of a repository file; at most 300 lines per call."""
        p = resolve(path)
        if p is None or not p.is_file():
            return f"no such file: {path}"
        rows = p.read_text(errors="replace").split("\n")
        start = max(start, 1)
        end = min(end or len(rows), len(rows), start + 299)
        return "\n".join(f"{i:5} {rows[i - 1]}" for i in range(start, end + 1))

    def write_file(path: str, content: str) -> str:
        """Replace (or create) an allowed file."""
        if not may_write(path):
            return f"refused: `{path}` is not one of the files you may change ({', '.join(allowed)})"
        p = resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content if content.endswith("\n") else content + "\n")
        changed.add(path)
        return "written"

    def edit_file(path: str, search: str, replace: str) -> str:
        """Replace one unique occurrence of `search` in an allowed file."""
        if not may_write(path):
            return f"refused: `{path}` is not one of the files you may change ({', '.join(allowed)})"
        p = resolve(path)
        text = p.read_text() if p.is_file() else ""
        n = text.count(search) if search else 0
        if n != 1:
            return f"`search` matches {n} places; it must match exactly one"
        p.write_text(text.replace(search, replace, 1))
        changed.add(path)
        return "edited"

    def run_check() -> str:
        """Run the migration's checks on the current changes."""
        problems = check()
        return problems or "no problems"
    run_check.__name__ = "check"

    return [read_file, write_file, edit_file, run_check], changed


def revert(ctx: RunContext, paths: set[str]) -> None:
    """Put changed files back as committed; remove files the agent created."""
    for path in paths:
        if ctx.git("ls-files", "--", path).strip():
            ctx.git("checkout", "HEAD", "--", path)
        else:
            (ctx.workdir / path).unlink(missing_ok=True)
