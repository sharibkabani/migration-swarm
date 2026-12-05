"""js-to-ts tools for the core tail agent. The agent finishes the units the workers could not, and may edit any
migrated file to make the whole project consistent. Edits stay in memory; check() writes them to the tree, runs
the judge's static checks on every changed file plus the rest of the project, and puts the tree back."""

from __future__ import annotations

import re

from migration_swarm.core.context import RunContext
from migration_swarm.migrations.js_to_ts import prompts
# not `from ..js_to_ts import judge`: the package's `judge` attribute is its judge() hook, not this module
from migration_swarm.migrations.js_to_ts.judge import revert_unit, static_verdicts, tests_with, write_unit
from migration_swarm.migrations.js_to_ts.prompts import ts_name

SYSTEM = """You finish a migration from JavaScript to strict TypeScript. Cheap parallel workers converted most files; you get the files they could not finish, and you may also edit any already-converted .ts file when the fix belongs there (e.g. a type that other files need to see differently). Make the whole project pass.

Rules (a deterministic judge checks every changed file, then runs the test suite):
1. Only add or change types. Do not change logic, control flow, values, strings, error messages, export shapes or statement order; do not delete code; never rename identifiers or introduce new variables. The judge compares each file's emitted JavaScript with the original token by token.
2. `strict: true` with zero errors. Forbidden: `any` (explicit or implicit), `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `as unknown as`. At most {as_cast} `as` casts and {nn} non-null `!` assertions per file.
3. Module syntax:
{module_rules}
4. Shared types live in `{shared_path}` (you may edit it: type declarations only).

Tools:
- read_file(path, start, end): numbered lines of a file (your draft for files you changed). `orig:<path.js>` reads the original JavaScript. Read only the ranges you need.
- edit_many(path, edits): several changes to one file at once, as a list of {{"search": ..., "replace": ...}}, followed by one check(). Prefer it: every tool call costs a model step, and every check runs the tests. edit_file(path, search, replace) makes a single change. write_file(path, content) replaces a whole file; use it only for small files. All three return the result of check(), so you rarely need to call check() yourself; edits also show the changed lines with their new numbers, so re-read a file only for parts you have not seen.
- check(): the judge's static checks on everything you changed, plus errors your changes cause elsewhere; when those pass, it also runs the test suite.
Fix what is reported and stop when it reports "all static checks pass; tests pass". Be economical: every tool result stays in your context, and several independent edits can go in one turn."""

READ_MAX_LINES = 300


def fixer(ctx: RunContext, setup: dict, unit_files: dict[str, list[str]], residue: list[str], units: dict):
    commit = setup["setup_commit"]
    source_of = {ts_name(f): f for fs in unit_files.values() for f in fs}
    unit_of = {f: uid for uid, fs in unit_files.items() for f in fs}
    migrated = {t for t, js in source_of.items()
                if units[unit_of[js]]["status"] in ("accepted", "degraded") and (ctx.workdir / t).exists()}
    targets = {ts_name(f) for uid in residue for f in unit_files[uid]}
    shared = setup["shared_types_path"]
    editable = migrated | targets | ({shared} if (ctx.workdir / shared).exists() else set())
    base: dict[str, str] = {}      # text each editable file starts from (accepted text, or the workers' last draft)
    drafts: dict[str, str] = {}    # the agent's changes
    lines = []
    for uid in residue:
        if units[uid]["status"] == "degraded":  # polish: tighten an accepted file that used the lifted budgets
            for js in unit_files[uid]:
                t = ts_name(js)
                drafts[t] = base[t] = (ctx.workdir / t).read_text()
            esc = {k: v for k, v in (units[uid].get("escapes") or {}).items() if v}
            lines.append(f"`{uid}` is converted but over the strict budgets (accepted in degraded mode): {esc}. "
                         "Remove the `any` and reduce casts/`!` to within the budgets with precise types.")
            continue
        hist = units[uid]["history"]
        last = next((h["output_files"] for h in reversed(hist) if h.get("output_files")), None) or {}
        seed = {k: v for f in unit_files[uid] for k, v in (setup.get("initial_drafts", {}).get(f) or {}).get("files", {}).items()}
        for js in unit_files[uid]:
            t = ts_name(js)  # start from the workers' last draft, else the compiler-inferred one, else the source
            prev = last.get(t) if last.get(t) and not prompts.MARKER.search(last[t]) else None  # never a broken draft
            drafts[t] = base[t] = prev or seed.get(t) or ctx.git("show", f"{commit}:{js}") + "\n"
        if not hist:  # the lead pass: no worker has tried it; other units will be typed against your result
            lines.append(f"`{uid}`: convert it first. Other modules depend on it and are converted after it, against "
                         "the types you give it, so make its exported and instance types precise and complete.")
            continue
        reasons = hist[-1]["reasons"][:10]
        lines.append(f"`{uid}` (not converted; your draft starts from the workers' last attempt) was rejected for:\n"
                     + "\n".join(f"- {r[:400]}" for r in reasons))
    lines.insert(0, f"Files to finish: {', '.join(sorted(targets))}. Already converted (editable): "
                    f"{', '.join(sorted(migrated)) or 'none'}.")
    root = ctx.workdir.resolve()
    reported: set[str] = set()  # problems check() has already shown in full (they stay in the agent's context)

    def current(path: str) -> str | None:
        if path in drafts:
            return drafts[path]
        if path.startswith("orig:"):
            try:
                return ctx.git("show", f"{commit}:{path[5:]}")
            except Exception:
                return None
        p = (ctx.workdir / path).resolve()
        return p.read_text(errors="replace") if p.is_relative_to(root) and p.is_file() else None

    def read_file(path: str, start: int = 1, end: int | None = None) -> str:
        """Numbered lines start..end (1-based, inclusive) of a repo file; at most 300 lines per call."""
        text = current(path)
        if text is None:
            return f"no such file: {path}"
        rows = text.split("\n")
        start = max(start, 1)
        end = min(end or len(rows), len(rows), start + READ_MAX_LINES - 1)
        out = "\n".join(f"{i:5} {rows[i - 1]}" for i in range(start, end + 1))
        return out + (f"\n... ({len(rows)} lines total)" if end < len(rows) else "")

    def _set(path: str, text: str) -> None:
        if prompts.MARKER.search(text):
            raise ValueError("the result would contain `<<<<<<<`/`=======`/`>>>>>>>` marker lines; write plain code")
        if path not in base:
            base[path] = current(path) or ""
        drafts[path] = text if text.endswith("\n") else text + "\n"

    def write_file(path: str, content: str) -> str:
        """Replace the whole content of an editable .ts file."""
        if path not in editable:
            return f"refused: `{path}` is not an editable file (the files to finish and converted .ts files)"
        try:
            _set(path, content)
        except ValueError as e:
            return f"refused: {e}"
        return "written. check(): " + check()

    def _apply(path: str, text: str, search: str, replace: str) -> tuple[str | None, str]:
        """One snippet edit on `text`: exact unique match, else a whitespace-insensitive whole-line match."""
        hits = text.count(search) if search else 0
        if hits == 1:  # exact snippet (may be part of a line)
            return text.replace(search, replace, 1), ""
        if hits > 1:
            return None, f"`search` matches {hits} places; include more surrounding text"
        problems: list[str] = []
        block = f"<<<<<<< SEARCH {path}\n{search.rstrip(chr(10))}\n=======\n{replace.rstrip(chr(10))}\n>>>>>>> REPLACE\n"
        out = prompts.apply_edits(block, {path: text}, problems)
        return (None, problems[0]) if problems else (out[path], "")

    def edit_file(path: str, search: str, replace: str) -> str:
        """Replace one unique occurrence of `search` in an editable .ts file with `replace`."""
        return edit_many(path, [{"search": search, "replace": replace}])

    def edit_many(path: str, edits: list[dict]) -> str:
        """Apply several edits to one editable file in order (each {"search", "replace"}), then run check() once.
        All or nothing: if any edit does not apply, none are kept."""
        if path not in editable:
            return f"refused: `{path}` is not an editable file"
        text = current(path) or ""
        for n, e in enumerate(edits, 1):
            text, err = _apply(path, text, str(e.get("search", "")), str(e.get("replace", "")))
            if text is None:
                return f"edit {n} of {len(edits)}: {err}; nothing was applied"
        try:
            _set(path, text)
        except ValueError as e:
            return f"refused: {e}"
        return (f"edited ({len(edits)} change{'s' if len(edits) != 1 else ''}); now:\n"
                + _snippets(drafts[path], [str(e.get("replace", "")) for e in edits]) + "\ncheck(): " + check())

    def changed_units() -> dict[str, dict]:
        """uid -> candidate for every unit whose files the agent changed (residue units always)."""
        uids = set(residue) | {unit_of[source_of[t]] for t in drafts if t in source_of and drafts[t] != base.get(t)}
        return {uid: {"files": {ts_name(f): drafts.get(ts_name(f)) or current(ts_name(f)) or "" for f in unit_files[uid]},
                      "degraded": False} for uid in uids}

    def check() -> str:
        """Run the judge's static checks on everything you changed, and report errors it causes elsewhere."""
        cands = changed_units()
        groups = {uid: unit_files[uid] for uid in cands}
        saved = {t: (ctx.workdir / t).read_text() for t in drafts if t not in targets and (ctx.workdir / t).exists()}
        shared_new = drafts.get(shared) if drafts.get(shared) != base.get(shared) else None
        for c in cands.values():
            write_unit(ctx, c["files"])
        if shared_new is not None:
            (ctx.workdir / shared).write_text(shared_new)
        try:
            verdicts, collateral = static_verdicts(ctx, setup, groups, cands, set())
        finally:
            for uid, fs in groups.items():
                if uid in residue:
                    revert_unit(ctx, commit, fs)
            for t, text in saved.items():
                (ctx.workdir / t).write_text(text)
        reasons = [r for v in verdicts.values() for r in v.reasons]
        reasons += [f"{d['file']}:{d['line']} TS{d['code']}: {d['message']}" for d in collateral[:15]]
        if reasons:
            return _report(reasons[:30], reported)
        # static checks pass: run the tests too, as the judge will (runtime problems are invisible to tsc)
        migrated_units = sorted({unit_of[source_of[t]] for t in migrated} | set(cands))
        return "all static checks pass; " + tests_with(ctx, setup, unit_files, migrated_units)

    def collect() -> tuple[dict[str, dict], dict[str, str]]:
        """(candidates by unit, other changed files such as the shared types file)."""
        extra = {shared: drafts[shared]} if shared in drafts and drafts[shared] != base.get(shared) else {}
        return changed_units(), extra

    lines.append("check() on your starting drafts reports:\n" + check())  # saves the agent its first round trip
    b = ctx.cfg["escape_budgets"]
    system = SYSTEM.format(as_cast=b["as_cast"], nn=b["non_null_assertion"],
                           module_rules=prompts.MODULE_RULES[setup["module_style"]], shared_path=shared)
    return system, "\n\n".join(lines), [read_file, edit_many, edit_file, write_file, check], collect


def _report(reasons: list[str], reported: set[str]) -> str:
    """Problems for the agent: new ones in full, ones it was already shown cut to a short line (every check result
    stays in its context, so repeating them in full on every edit only pays for the same tokens again)."""
    new, old = [], []
    for r in reasons:
        key = re.sub(r"\d+", "#", r)  # the same problem after an edit moved its line
        (old if key in reported else new).append(r)
        reported.add(key)
    out = [r[:500] for r in new]
    if old:
        out.append(f"still present ({len(old)}, shown in full before):")
        out += ["  " + r.split("\n")[0][:100] for r in old]
    return "\n".join(out)


def _snippets(text: str, replacements: list[str], around: int = 2, max_lines: int = 60) -> str:
    """The edited regions of `text` as numbered lines, so the agent sees the result and the new line numbers
    without re-reading the file (every read stays in its context and is paid for again as new context)."""
    rows = text.split("\n")
    keep: set[int] = set()
    for rep in replacements:
        at = text.find(rep) if rep.strip() else -1
        if at < 0:
            continue
        first = text.count("\n", 0, at)
        last = first + rep.rstrip("\n").count("\n")
        keep.update(range(max(first - around, 0), min(last + around, len(rows) - 1) + 1))
    out, prev = [], None
    for i in sorted(keep)[:max_lines]:
        if prev is not None and i > prev + 1:
            out.append("  ...")
        out.append(f"{i + 1:5} {rows[i]}")
        prev = i
    return "\n".join(out)
