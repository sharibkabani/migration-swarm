"""Rust side of py-to-rust: the toolchain image, the crate the pack owns (Cargo.toml, lib.rs), cargo builds with
errors attributed to files, the escape scan of Rust sources and the check of the Python shims."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
from pathlib import Path

from migration_swarm.core import sandbox
from migration_swarm.core.context import RunContext
from migration_swarm.migrations.py_to_rust.analyzer import rust_mod

TOOLCHAIN = Path(__file__).parent / "toolchain"
CRATE = "rust"
LIB = "_native"  # the extension module: <package>/_native.abi3.so
SHARED = f"{CRATE}/src/shared.rs"
PYO3 = "0.30"
TOOLCHAIN_VERSION = "1.99"  # must match the Dockerfile's --default-toolchain
DEPENDENCIES = {  # the crates workers may use; changing the set is the config agent's job
    "pyo3": '{ version = "=0.30.1", features = ["extension-module", "abi3-py39"] }',
    "regex": '"1.13"',
    "fancy-regex": '"0.21"',
    "once_cell": '"1"',
    "smallvec": '"1"',
}
ESCAPE_KEYS = ["py_eval", "unsafe", "py_logic_kept", "py_callback", "unwrap", "lint_allow"]


def image() -> str:
    """Build the toolchain image once per Dockerfile version."""
    digest = hashlib.sha256((TOOLCHAIN / "Dockerfile").read_bytes()).hexdigest()[:12]
    tag = f"msw-py-rust:{digest}"
    if not sandbox.image_exists(tag):
        r = subprocess.run(["docker", "build", "-t", tag, str(TOOLCHAIN)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"building {tag} failed:\n{r.stderr[-3000:]}")
    return tag


def cargo_toml() -> str:
    deps = "\n".join(f"{k} = {v}" for k, v in DEPENDENCIES.items())
    return f"""# Written by migration-swarm: the Rust half of this package (a PyO3 extension). Build:
#   cargo build --release --manifest-path rust/Cargo.toml, then copy target/release/lib{LIB}.so to
#   <package>/{LIB}.abi3.so
[package]
name = "msw_native"
version = "0.1.0"
edition = "2021"
publish = false

[lib]
name = "{LIB}"
crate-type = ["cdylib"]
path = "src/lib.rs"

[dependencies]
{deps}

[profile.dev]
opt-level = 1
"""


def rs_module(dotted: str) -> str:
    """Rust module name for a Python module (`pkg.sub.mod` -> `pkg_sub_mod`)."""
    return rust_mod(dotted)


def rs_path(name: str) -> str:
    return f"{CRATE}/src/{name}.rs"


def rust_files(workdir: Path) -> list[str]:
    """Module files of migrated units in the tree (lib.rs and shared.rs are the pack's)."""
    src = workdir / CRATE / "src"
    return sorted(p.stem for p in src.glob("*.rs") if p.stem not in ("lib", "shared")) if src.exists() else []


def lib_rs(mods: list[str], shared: bool, registered: list[str] | None = None) -> str:
    """registered: the modules that define `register` (default all). A draft without it is still compiled but not
    called, so it fails its own API check instead of breaking the build for every unit (sqlparse 12-09)."""
    regs = "".join(f"""    let m = PyModule::new(py, "{m}")?;
    {m}::register(&m)?;
    parent.add_submodule(&m)?;
""" for m in mods if registered is None or m in registered)
    return ("// Written by migration-swarm from the migrated modules; do not edit.\n"
            + ("pub mod shared;\n" if shared else "") + "".join(f"pub mod {m};\n" for m in mods)
            + f"""
use pyo3::prelude::*;

#[pymodule]
fn {LIB}(parent: &Bound<'_, PyModule>) -> PyResult<()> {{
    #[allow(unused_variables)]
    let py = parent.py();
{regs}    Ok(())
}}
""")


def write_crate(workdir: Path) -> None:
    """Cargo.toml (if absent) and lib.rs from the module files in the tree."""
    d = workdir / CRATE
    (d / "src").mkdir(parents=True, exist_ok=True)
    if not (d / "Cargo.toml").exists():
        (d / "Cargo.toml").write_text(cargo_toml())
    (d / "src" / "lib.rs").write_text(lib_rs(rust_files(workdir), (d / "src" / "shared.rs").exists()))


def _cargo(ctx: RunContext, args: str, *, network: bool = False, timeout_s: int = 1800) -> sandbox.SandboxResult:
    target = ctx.run_dir / "cargo-target"
    target.mkdir(exist_ok=True)
    return sandbox.run(ctx.workdir, image(), f"cd {CRATE} && cargo {args}", network=network, timeout_s=timeout_s,
                       env={"CARGO_TARGET_DIR": "/target"}, mounts=[sandbox.Mount(target, "/target", read_only=False)])


def fetch(ctx: RunContext) -> None:
    r = _cargo(ctx, "fetch", network=True)
    if not r.ok:
        raise RuntimeError(f"cargo fetch failed:\n{r.output[-3000:]}")


def build(ctx: RunContext, *, release: bool = False) -> tuple[Path | None, list[dict]]:
    """cargo build. Returns (path of the built extension or None, errors as {file, line, rendered})."""
    profile = "release" if release else "debug"
    r = _cargo(ctx, "build --offline --message-format=json-diagnostic-rendered-ansi"
                    + (" --release" if release else ""))
    errors = []
    for line in r.output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        m = msg.get("message") if msg.get("reason") == "compiler-message" else None
        if not m or m.get("level") not in ("error", "error: internal compiler error"):
            continue
        span = next((s for s in m.get("spans", []) if s.get("is_primary")), None)
        errors.append({"file": f"{CRATE}/{span['file_name']}" if span else None,
                       "line": span["line_start"] if span else 0,
                       "rendered": re.sub(r"\x1b\[[0-9;]*m", "", m.get("rendered") or m.get("message", ""))[:3000]})
    so = ctx.run_dir / "cargo-target" / profile / f"lib{LIB}.so"
    if r.ok and so.exists():
        return so, []
    if not errors:
        errors.append({"file": None, "line": 0, "rendered": r.output[-3000:]})
    return None, errors


# ---- escape scan ---------------------------------------------------------------------------------

def code_only(src: str) -> str:
    """Rust source with comments and string literals blanked (line numbers kept)."""
    out = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), src, flags=re.S)
    out = re.sub(r'r#*"(?:.|\n)*?"#*|"(?:\\.|[^"\\])*"', lambda m: '"' + re.sub(r"[^\n]", " ", m.group(0)[1:-1]) + '"', out)
    return re.sub(r"//[^\n]*", "", out)


RUST_ESCAPES = {
    "py_eval": re.compile(r"PyModule::from_code|py_run!|\.(?:run|eval)(?:_bound)?\s*\(\s*c?\""
                          r"|\bpy\.(?:run|eval)(?:_bound)?\s*\("),
    "unsafe": re.compile(r"\bunsafe\b"),
    "unwrap": re.compile(r"\.unwrap\(\)|\.expect\(|\bpanic!|\btodo!|\bunimplemented!"),
    "lint_allow": re.compile(r"#!?\[\s*allow\s*\("),
}
IMPORT = re.compile(r"(?:PyModule::import|\.import)(?:_bound)?\s*\(\s*(?:py\s*,\s*)?\"([\w.]+)\"")
EXCEPTION_ATTR = re.compile(r"\.getattr\(\s*\"\w*(?:Error|Exception|Warning)\"")  # the sanctioned callback (rule 7)
CONST_REGEX = re.compile(r"Regex::new\(\s*r?#*\"")  # a constant pattern: .unwrap() on it is a build-time certainty


def scan_rust(src: str, packages: list[str]) -> tuple[dict[str, int], list[dict]]:
    counts: dict[str, int] = {k: 0 for k in ESCAPE_KEYS}
    sites: list[dict] = []
    code = code_only(src).splitlines()
    raw = src.splitlines()
    for i, line in enumerate(code, 1):
        for kind, rx in RUST_ESCAPES.items():
            n = len(rx.findall(line))
            if kind == "unwrap" and n and CONST_REGEX.search(line):
                n = 0
            if n:
                counts[kind] += n
                sites.append({"kind": kind, "line": i})
        if "import" in line:
            near = " ".join(raw[i - 1:i + 2])  # an import chained into .getattr("XError") may wrap a line
            for mod in IMPORT.findall(raw[i - 1]):
                if mod.split(".")[0] in packages and not EXCEPTION_ATTR.search(near):  # project Python, not an exception class
                    counts["py_callback"] += 1
                    sites.append({"kind": "py_callback", "line": i})
    return counts, sites


# ---- shims ---------------------------------------------------------------------------------------

def _literal(node: ast.AST) -> bool:
    try:
        ast.literal_eval(node)
        return True
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False


def _exception_class(node: ast.ClassDef, known: set[str]) -> bool:
    """An exception class: a base is Exception, an *Error/*Exception/*Warning name, or an exception class defined
    earlier in the module. Exception classes stay Python (worker rule 7), methods included: PyO3 can only declare
    empty ones, and a custom __init__/__str__ is what the tests check (jmespath 12-09)."""
    names = {b.id if isinstance(b, ast.Name) else b.attr for b in node.bases if isinstance(b, (ast.Name, ast.Attribute))}
    return any(n in known or n in ("Exception", "BaseException") or n.endswith(("Error", "Exception", "Warning"))
               for n in names)


def scan_shim(src: str) -> tuple[dict[str, int], list[dict], list[str]]:
    """Python logic left in a shim. Allowed: docstring, imports, aliases (`x = _rs.x`), literal constants,
    `__all__`, exception classes. Returns (counts, sites, problems)."""
    counts = {"py_logic_kept": 0, "py_eval": 0}
    sites: list[dict] = []
    exceptions: set[str] = set()
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return counts, sites, [f"syntax error at line {e.lineno}: {e.msg}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("exec", "eval", "compile"):
            counts["py_eval"] += 1
            sites.append({"kind": "py_eval", "line": node.lineno})
    for i, node in enumerate(tree.body):
        if i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and (
                isinstance(node.value, (ast.Name, ast.Attribute)) or _literal(node.value)):
            continue
        if isinstance(node, ast.ClassDef) and _exception_class(node, exceptions):
            exceptions.add(node.name)
            continue
        if isinstance(node, ast.ClassDef) and node.bases and not node.decorator_list and all(
                isinstance(x, ast.Pass) or isinstance(x, ast.Expr) and isinstance(x.value, ast.Constant) for x in node.body):
            continue  # an empty subclass
        n = sum(isinstance(x, ast.stmt) for x in ast.walk(node))
        counts["py_logic_kept"] += n
        sites.append({"kind": "py_logic_kept", "line": node.lineno})
    return counts, sites, []
