"""js-to-ts tools for the core residue fixer: read any repo file, write/edit only the residue .ts files (kept
in memory), and check the drafts with the judge's static checks (strict tsc, escape budgets, runtime drift)."""

from __future__ import annotations

from migration_swarm.core.context import RunContext
from migration_swarm.migrations.js_to_ts import prompts
# not `from ..js_to_ts import judge`: the package's `judge` attribute is its judge() hook, not this module
from migration_swarm.migrations.js_to_ts.judge import revert_unit, static_verdicts, write_unit
from migration_swarm.migrations.js_to_ts.prompts import ts_name

SYSTEM = """You finish a migration from JavaScript to strict TypeScript that parallel workers could not complete. The other source files are already migrated and accepted: read them for their types, but you can only write the files you are assigned.

Rules (a deterministic judge checks every one):
1. Only add types. Do not change logic, control flow, values, strings, error messages, export shapes or statement order; do not delete code; never rename identifiers or introduce new variables. The judge compares the emitted JavaScript with the original token by token.
2. `strict: true` with zero errors. Forbidden: `any` (explicit or implicit), `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `as unknown as`. At most {as_cast} `as` casts and {nn} non-null `!` assertions per file.
3. Module syntax:
{module_rules}
4. Shared types live in `{shared_path}` (read it; import with `import type`).

Tools: read_file(path), write_file(path, content) for a whole assigned file, edit_file(path, search, replace) to change one unique snippet of an assigned file, check() to run the judge's static checks on your drafts. Start from the drafts you are given, fix what check() reports, and stop when check() passes (the judge then runs the test suite). Work efficiently: prefer edit_file over rewriting whole files."""


def fixer(ctx: RunContext, setup: dict, unit_files: dict[str, list[str]], residue: list[str], units: dict):
    targets = {ts_name(f): f for uid in residue for f in unit_files[uid]}
    commit = setup["setup_commit"]
    drafts: dict[str, str] = {}
    lines = [f"Assigned files: {', '.join(f'`{f}` -> `{t}`' for t, f in targets.items())}."]
    for uid in residue:
        hist = units[uid]["history"]
        last = next((h["output_files"] for h in reversed(hist) if h.get("output_files")), None) or {}
        drafts.update({p: c for p, c in last.items() if p in targets})
        reasons = (hist[-1]["reasons"] if hist else [])[:12]
        lines.append(f"`{uid}`: the workers' last attempt was rejected for:\n" + "\n".join(f"- {r}" for r in reasons))
    for t, js in targets.items():
        if t not in drafts:  # no usable draft: start from the original source
            drafts[t] = ctx.git("show", f"{commit}:{js}") + "\n"
    lines.append("Your starting drafts are loaded; read them with read_file.")
    root = ctx.workdir.resolve()

    def read_file(path: str) -> str:
        """Read a repository file (path relative to the repo root). Assigned files return your current draft."""
        if path in drafts:
            return drafts[path]
        p = (ctx.workdir / path).resolve()
        if not p.is_relative_to(root) or not p.is_file():
            return f"no such file: {path}"
        return p.read_text(errors="replace")[:120000]

    def write_file(path: str, content: str) -> str:
        """Replace the whole content of one of your assigned .ts files."""
        if path not in targets:
            return f"refused: you may only write {', '.join(targets)}"
        drafts[path] = content if content.endswith("\n") else content + "\n"
        return "written; run check()"

    def edit_file(path: str, search: str, replace: str) -> str:
        """Replace one unique occurrence of `search` in an assigned file with `replace`."""
        if path not in targets:
            return f"refused: you may only edit {', '.join(targets)}"
        problems: list[str] = []
        block = f"<<<<<<< SEARCH {path}\n{search.rstrip(chr(10))}\n=======\n{replace.rstrip(chr(10))}\n>>>>>>> REPLACE\n"
        out = prompts.apply_edits(block, {path: drafts[path]}, problems)
        if problems:
            return problems[0]
        drafts[path] = out[path]
        return "edited; run check()"

    def check() -> str:
        """Run the judge's static checks (strict tsc, escape budgets, runtime drift) on your drafts."""
        groups = {uid: unit_files[uid] for uid in residue}
        cands = {uid: {"files": {ts_name(f): drafts[ts_name(f)] for f in fs}} for uid, fs in groups.items()}
        for c in cands.values():
            write_unit(ctx, c["files"])
        try:
            verdicts, collateral = static_verdicts(ctx, setup, groups, cands, set())
        finally:
            for fs in groups.values():
                revert_unit(ctx, commit, fs)
        reasons = [r for v in verdicts.values() for r in v.reasons]
        reasons += [f"(in an accepted file you broke) {d['file']}:{d['line']} TS{d['code']}: {d['message']}"
                    for d in collateral[:10]]
        return "all static checks pass" if not reasons else "\n".join(reasons[:40])

    def collect() -> dict[str, dict]:
        return {uid: {"files": {ts_name(f): drafts[ts_name(f)] for f in unit_files[uid]}, "degraded": False}
                for uid in residue}

    b = ctx.cfg["escape_budgets"]
    system = SYSTEM.format(as_cast=b["as_cast"], nn=b["non_null_assertion"],
                           module_rules=prompts.MODULE_RULES[setup["module_style"]], shared_path=setup["shared_types_path"])
    return system, "\n\n".join(lines), [read_file, write_file, edit_file, check], collect
