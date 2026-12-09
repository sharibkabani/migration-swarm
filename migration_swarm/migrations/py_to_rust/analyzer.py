"""analyze (py-to-rust): source modules, their Python import graph and code size, from `ast` (nothing executes)."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

from migration_swarm.core.context import RunContext
from migration_swarm.core.planner import strongly_connected_components

TEST_RE = r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)test\.py$|(^|/)conftest\.py$"
RUST_KEYWORDS = {"as", "break", "const", "continue", "crate", "else", "enum", "extern", "false", "fn", "for", "if",
                 "impl", "in", "let", "loop", "match", "mod", "move", "mut", "pub", "ref", "return", "self", "static",
                 "struct", "super", "trait", "true", "type", "unsafe", "use", "where", "while", "async", "await",
                 "dyn", "abstract", "become", "box", "do", "final", "macro", "override", "priv", "typeof", "unsized",
                 "virtual", "yield", "try", "gen", "lib", "shared"}  # lib/shared: files the pack owns


def code_lines(src: str) -> int:
    """Lines holding code: no blanks, comments or docstring-only lines."""
    lines: set[int] = set()
    try:
        for t in tokenize.generate_tokens(io.StringIO(src).readline):
            if t.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
                          tokenize.ENDMARKER):
                continue
            if t.type == tokenize.STRING and t.line.strip().startswith(('"""', "'''", 'r"""')):
                continue
            lines.update(range(t.start[0], t.end[0] + 1))
    except (tokenize.TokenError, SyntaxError):
        return len([ln for ln in src.splitlines() if ln.strip()])
    return len(lines)


def module_name(workdir: Path, path: str) -> tuple[str, str]:
    """(dotted module name, import root) for a source file: walk up while the directory is a package."""
    p = Path(path)
    parts = [] if p.name == "__init__.py" else [p.stem]
    d = p.parent
    while (workdir / d / "__init__.py").exists() and str(d) != ".":
        parts.insert(0, d.name)
        d = d.parent
    return ".".join(parts), str(d)


def rust_mod(dotted: str) -> str:
    name = re.sub(r"\W", "_", dotted.replace(".", "_")).lower()
    return name + "_" if name in RUST_KEYWORDS else name


def _imports(tree: ast.AST, dotted: str, is_pkg: bool, known: set[str]) -> set[str]:
    """Project modules this module imports. `from pkg import sub` depends on `pkg.sub` only, not on pkg's
    __init__ (that would put every submodule in a cycle with its package)."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = dotted.split(".")
                base = base[: len(base) - node.level + (1 if is_pkg else 0)]
                mod = ".".join([*base, node.module] if node.module else base)
            else:
                mod = node.module or ""
            subs = {f"{mod}.{a.name}" for a in node.names} & known
            out.update(subs)
            if len(subs) < len(node.names):
                out.add(mod)
    return out & known


def analyze(ctx: RunContext) -> dict:
    from migration_swarm.migrations.py_to_rust.rust import scan_shim  # (rust imports this module)
    wd = ctx.workdir
    rx = re.compile(TEST_RE)
    found = sorted(
        str(p.relative_to(wd)) for d in ctx.repo.source_dirs for p in (wd / d).rglob("*.py")
        if not rx.search(str(p.relative_to(wd))) and ".venv" not in p.parts)
    # A module that is already only imports, re-exports and constants (a typical __init__.py) has nothing to port.
    as_is = [f for f in found if not scan_shim((wd / f).read_text())[0]["py_logic_kept"]]
    files = [f for f in found if f not in as_is]
    mods = {f: module_name(wd, f) for f in found}
    by_name = {m: f for f, (m, _) in mods.items()}
    edges: dict[str, list[str]] = {}
    loc: dict[str, int] = {}
    for f in files:
        src = (wd / f).read_text()
        loc[f] = code_lines(src)
        tree = ast.parse(src, filename=f)
        deps = {by_name[m] for m in _imports(tree, mods[f][0], f.endswith("__init__.py"), set(by_name))}
        edges[f] = sorted(deps & set(files) - {f})
    mods = {f: m for f, m in mods.items() if f in files}
    roots = sorted({r for _, r in mods.values()})
    packages = sorted({m.split(".")[0] for m, _ in mods.values()})
    cycles = [c for c in strongly_connected_components(files, {k: set(v) for k, v in edges.items()}) if len(c) > 1]
    return {"files": files, "edges": edges, "loc": loc, "total_loc": sum(loc.values()), "cycles": cycles,
            "modules": {f: m for f, (m, _) in mods.items()}, "import_roots": roots, "packages": packages,
            "package_dir": str(Path(roots[0]) / packages[0]) if len(packages) == 1 and len(roots) == 1 else None,
            "kept_as_is": as_is}
