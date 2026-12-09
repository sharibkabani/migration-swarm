"""py-to-rust tools for the core tail agent. The agent finishes the units the workers could not, and may edit any
ported module (its .rs and shim) or shared.rs. Edits stay in memory; check() writes them to the tree, builds the
crate, runs the judge's escape and API checks and the tests, then puts the tree back."""

from __future__ import annotations

from migration_swarm.core.context import RunContext
from migration_swarm.core.edits import MARKER, apply_edits, report_problems, snippets
from migration_swarm.migrations.py_to_rust import rust
from migration_swarm.migrations.py_to_rust.judge import check_tree, regenerate_lib, unit_paths, write_unit
from migration_swarm.migrations.py_to_rust.prompts import WORKER_SYSTEM

READ_MAX_LINES = 300

SYSTEM = """You finish a port of a Python package to Rust (PyO3). Cheap parallel workers ported most modules; you get the modules they could not finish, and you may also edit any already-ported module (its `rust/src/<name>.rs` and its `.py` shim) or `rust/src/shared.rs` when the fix belongs there. Make the whole crate build and the whole test suite pass.

The rules every module must meet (the judge enforces them):
{rules}

Tools:
- read_file(path, start, end): numbered lines of a file (your draft for files you changed). `orig:<path.py>` reads the original Python. Read only the ranges you need.
- edit_many(path, edits): several changes to one file at once, as a list of {{"search": ..., "replace": ...}}, followed by one check(). Prefer it: every tool call costs a model step, and every check rebuilds and runs the tests. edit_file(path, search, replace) makes one change. write_file(path, content) replaces a whole file (use it to create a missing .rs). All three return the result of check(); edits also show the changed lines with their new numbers.
- check(): cargo build, escape and API checks on everything you changed, then the test suite.
Fix what is reported and stop when check() reports "build, escapes and API: ok" and "tests pass". Be economical: every tool result stays in your context."""


def fixer(ctx: RunContext, setup: dict, unit_files: dict[str, list[str]], residue: list[str], units: dict):
    from migration_swarm.migrations.py_to_rust import _analysis
    analysis = _analysis(ctx)
    commit = setup["setup_commit"]
    unit_of = {p: uid for uid, fs in unit_files.items() for p in unit_paths(analysis, fs)}
    ported = {p for uid, fs in unit_files.items() if units[uid]["status"] in ("accepted", "degraded")
              for p in unit_paths(analysis, fs) if (ctx.workdir / p).exists()}
    targets = {p for uid in residue for p in unit_paths(analysis, unit_files[uid])}
    editable = ported | targets | {rust.SHARED}
    base: dict[str, str] = {}
    drafts: dict[str, str] = {}
    lines = []
    for uid in residue:
        paths = unit_paths(analysis, unit_files[uid])
        if units[uid]["status"] == "degraded":
            for p in paths:
                drafts[p] = base[p] = (ctx.workdir / p).read_text()
            esc = {k: v for k, v in (units[uid].get("escapes") or {}).items() if v}
            lines.append(f"`{uid}` is ported but over the strict budgets (accepted in degraded mode): {esc}. "
                         "Move the remaining Python logic into Rust and remove the callbacks and unwraps.")
            continue
        hist = units[uid]["history"]
        last = next((h["output_files"] for h in reversed(hist) if h.get("output_files")), None) or {}
        for p in paths:
            prev = last.get(p) if last.get(p) and not MARKER.search(last[p]) else None
            orig = ctx.git("show", f"{commit}:{p}") + "\n" if p.endswith(".py") else ""
            drafts[p] = base[p] = prev or orig
        if not hist:
            lines.append(f"`{uid}`: port it first; other modules depend on it.")
            continue
        lines.append(f"`{uid}` (not ported; your drafts start from the workers' last attempt) was rejected for:\n"
                     + "\n".join(f"- {r[:600]}" for r in hist[-1]["reasons"][:10]))
    lines.insert(0, f"Files to finish: {', '.join(sorted(targets))}. Already ported (editable): "
                    f"{', '.join(sorted(ported)) or 'none'}.")
    root = ctx.workdir.resolve()
    reported: set[str] = set()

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
        if MARKER.search(text):
            raise ValueError("the result would contain `<<<<<<<`/`=======`/`>>>>>>>` marker lines; write plain code")
        if path not in base:
            base[path] = current(path) or ""
        drafts[path] = text if text.endswith("\n") else text + "\n"

    def write_file(path: str, content: str) -> str:
        """Replace (or create) the whole content of an editable file."""
        if path not in editable:
            return f"refused: `{path}` is not editable (editable: the files to finish, ported modules, shared.rs)"
        try:
            _set(path, content)
        except ValueError as e:
            return f"refused: {e}"
        return "written. check(): " + check()

    def _apply(path: str, text: str, search: str, replace: str) -> tuple[str | None, str]:
        hits = text.count(search) if search else 0
        if hits == 1:
            return text.replace(search, replace, 1), ""
        if hits > 1:
            return None, f"`search` matches {hits} places; include more surrounding text"
        problems: list[str] = []
        block = f"<<<<<<< SEARCH {path}\n{search.rstrip(chr(10))}\n=======\n{replace.rstrip(chr(10))}\n>>>>>>> REPLACE\n"
        out = apply_edits(block, {path: text}, problems)
        return (None, problems[0]) if problems else (out[path], "")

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
                + snippets(drafts[path], [str(e.get("replace", "")) for e in edits]) + "\ncheck(): " + check())

    def edit_file(path: str, search: str, replace: str) -> str:
        """Replace one unique occurrence of `search` in an editable file with `replace`."""
        return edit_many(path, [{"search": search, "replace": replace}])

    def changed_units() -> dict[str, dict]:
        uids = set(residue) | {unit_of[p] for p in drafts if p in unit_of and drafts[p] != base.get(p)}
        return {uid: {"files": {p: drafts.get(p) or current(p) or "" for p in unit_paths(analysis, unit_files[uid])},
                      "degraded": False} for uid in uids}

    def check() -> str:
        """Build the crate, run the escape and API checks on everything you changed, then the tests."""
        cands = changed_units()
        touched = [p for c in cands.values() for p in c["files"]]
        if drafts.get(rust.SHARED) != base.get(rust.SHARED) and rust.SHARED in drafts:
            touched.append(rust.SHARED)
        saved = {p: (ctx.workdir / p).read_text() if (ctx.workdir / p).exists() else None for p in touched}
        for c in cands.values():
            write_unit(ctx, {p: t for p, t in c["files"].items() if t})
        if rust.SHARED in touched:
            write_unit(ctx, {rust.SHARED: drafts[rust.SHARED]})
        try:
            out = check_tree(ctx, setup, analysis, [f for uid in cands for f in unit_files[uid]])
        finally:
            for p, text in saved.items():
                if text is None:
                    (ctx.workdir / p).unlink(missing_ok=True)
                else:
                    (ctx.workdir / p).write_text(text)
            regenerate_lib(ctx, analysis)
        if out.startswith(("PROBLEMS", "BUILD FAILED")):
            head, _, rest = out.partition("\n")
            return head + "\n" + report_problems(rest.split("\n\n")[:30], reported)
        return out

    def collect() -> tuple[dict[str, dict], dict[str, str]]:
        extra = {rust.SHARED: drafts[rust.SHARED]} if rust.SHARED in drafts and drafts[rust.SHARED] != base.get(rust.SHARED) else {}
        return changed_units(), extra

    lines.append("check() on your starting drafts reports:\n" + check())
    rules = WORKER_SYSTEM.split("Rules:\n", 1)[1].format(package=setup["package"], lib=rust.LIB, pyo3=rust.PYO3,
                                                         rust=rust.TOOLCHAIN_VERSION)
    return SYSTEM.format(rules=rules), "\n\n".join(lines), [read_file, edit_many, edit_file, write_file, check], collect
