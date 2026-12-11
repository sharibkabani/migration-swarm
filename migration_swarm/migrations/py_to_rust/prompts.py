"""Prompts and reply parsing for py-to-rust workers, the shared-Rust contract and the steward."""

from __future__ import annotations

from migration_swarm.core.edits import parse_reply
from migration_swarm.migrations.py_to_rust import rust

LANGS = {"rust": ".rs", "rs": ".rs", "python": ".py", "py": ".py"}

WORKER_SYSTEM = """You port Python modules to Rust, one module (or one import cycle) at a time, inside a single PyO3 {pyo3} extension crate (Rust {rust}, edition 2021). The Python package keeps its import paths and public API, and its own unchanged test suite must still pass, so the port must behave identically. A deterministic judge builds the crate, compares the module's API with the original, scans for escapes and runs the tests. Follow every rule.

For each module `{package}/<path>.py` you write two files:
1. `rust/src/<name>.rs`: the logic, as `pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()>` that adds every public function, class and constant to `m`. The crate's `lib.rs` is generated: it declares `pub mod <name>;` for each ported module and calls `register` on a submodule named `<name>`. Do not write lib.rs or Cargo.toml.
2. the rewritten `<path>.py`: a thin shim that imports the Rust module and re-exports its names, so `import {package}.<x>` and every name the module defined still work:
   ```python
   from {package}.{lib} import <name> as _rs
   camelize = _rs.camelize
   PLURALS = _rs.PLURALS
   ```
   Keep the module docstring, `__all__`, `__version__` and imports other modules rely on. Any other Python statement left in the shim counts against the `py_logic_kept` budget.

Rules:
1. Same API: same names, kinds (function, class, constant) and signatures. Give every function `#[pyo3(signature = (a, b=None, *, c=1))]` matching the original's parameter names, order and defaults, so `inspect.signature` is unchanged. Raise the same exception types with the same messages (`PyValueError::new_err(...)`, `PyTypeError`, ...).
2. State that tests or callers mutate (module-level lists, sets, dicts such as rule tables) must stay one shared Python object: create it once in `register` (`PyList`, `PySet`, `PyDict`), add it to the module, and have your functions read it from the module at call time (keep a handle in a `GILOnceCell`/`PyOnceLock`), never from a Rust copy made at import.
3. Errors are `PyResult`: no `.unwrap()`, `.expect()`, `panic!`, `todo!` or `unimplemented!` outside the one-time initialization of constants (each counts against the `unwrap` budget; a panic surfaces as `PanicException`, not the error the tests expect). No `unsafe`, no `#[allow(...)]`.
4. Never run Python source from Rust (`py.run`, `py.eval`, `PyModule::from_code`): the unit is rejected. Calling back into Python (`py.import`, `getattr`, calling Python objects) is allowed only for stdlib types the API returns (datetime, Decimal) and callables the API takes as arguments; anything else counts against the `py_callback` budget.
5. Crates available: pyo3, regex (no look-around or backreferences), fancy-regex (supports them: `fancy_regex::Regex`, its `is_match`/`captures` return `Result`), once_cell, smallvec, and std. Translate Python `re` patterns carefully: `\\Z` is `\\z`, `(?P<n>...)` works in both crates, Python's case-insensitive flag is `(?i)`. Compile each regex once (`std::sync::LazyLock`).
6. Python `str` indexing is by code point: use `chars()`, never byte indices on non-ASCII text.
7. Exception classes the package defines stay Python: leave the `class ...Error(...)` in the shim and raise it from Rust by importing it (`py.import("{package}.<module>")?.getattr("<Name>")`); this callback is sanctioned.
8. Ported modules may `use crate::<other>::...` for other modules already in Rust; for modules still in Python, import them from Rust at call time.
9. PyO3 {pyo3} API (older names do not compile): `obj.cast::<PyDict>()` (not `downcast`), `s.to_cow()?` or `obj.extract::<String>()?` for text (`to_str` is unavailable under abi3), `pyo3::types::PyInt` for Python integers, `Bound<'py, T>` everywhere (no GIL refs), `PyModule::new(py, name)`, `m.add_function(wrap_pyfunction!(f, m)?)`."""

FULL_FORMAT = """Reply with every file in full, each in its own fenced block whose first line names it:

```python
# file: <path>.py
...
```
```rust
// file: rust/src/<name>.rs
...
```
Put the Python shim first and leave enough room to finish the Rust file. Start writing once the API and state design are clear."""

EDIT_FORMAT = """Edit your previous files: one block per change,

<<<<<<< SEARCH <path>
exact lines from the current file
=======
replacement lines
>>>>>>> REPLACE

or send a file in full as a fenced block (`// file: <path>` / `# file: <path>` as its first line) when most of it changes."""

DEGRADED_NOTE = """FINAL ATTEMPT (degraded mode): earlier attempts failed. You may keep the parts that are hard to port as Python in the shim (they count as `py_logic_kept`) and call back into Python where needed (`py_callback`), but port as much as you can to Rust. Still forbidden: running Python source from Rust (`py.run`/`py.eval`), `unsafe`, and any change in behaviour."""

CONTRACT_SYSTEM = """You design `rust/src/shared.rs` for a Python package that cheap worker models are about to port to Rust, one module each, in parallel, inside one PyO3 {pyo3} crate. Every ported module may `use crate::shared::...`, so cross-module Rust types stay consistent: one type per concept (tokens, nodes, options), conversion helpers between them and Python, and handles to the package's Python exception classes (which stay Python).

Rules: plain Rust with PyO3; no `#[pyfunction]`/`#[pymodule]` (shared.rs is not exposed to Python); no `.unwrap()`, `unsafe` or `#[allow]`; no Python source. Keep it small: only what at least two modules need. If nothing is shared, reply with an empty file (a comment only).

Reply with the file in one ```rust block whose first line is `// file: rust/src/shared.rs`."""


def api_line(name: str, d: dict) -> str:
    """One name of the original module's API, as the worker must reproduce it."""
    if d.get("kind") == "callable" and d.get("params") is not None:
        out, star = [], False
        for pname, kind, has_default in d["params"]:
            if kind == "KEYWORD_ONLY" and not star:
                out.append("*")
                star = True
            out.append(("*" if kind == "VAR_POSITIONAL" else "**" if kind == "VAR_KEYWORD" else "") + pname
                       + ("=..." if has_default else ""))
            star = star or kind == "VAR_POSITIONAL"
        return f"- function `{name}({', '.join(out)})`"
    if d.get("kind") == "class":
        what = "exception class (stays Python, rule 7)" if d.get("exception") else "class"
        return f"- {what} `{name}`" + (f", public members: {', '.join(d['members'][:40])}" if d.get("members") else "")
    return f"- {d.get('kind', 'value')} `{name}`" + (f" ({d['type']})" if d.get("type") else "")


def unit_files_for(analysis: dict, py_files: list[str]) -> list[str]:
    return [p for f in py_files for p in (f, rust.rs_path(rust.rs_module(analysis["modules"][f])))]


def worker_messages(*, analysis: dict, setup_info: dict, py_files: list[str], sources: dict[str, str],
                    api: dict[str, dict], deps: dict[str, str], shared: str | None, dependents: list[str],
                    retry: dict | None, degraded: bool) -> tuple[str, list[str]]:
    system = WORKER_SYSTEM.format(pyo3=rust.PYO3, rust=rust.TOOLCHAIN_VERSION, package=setup_info["package"],
                                  lib=rust.LIB)
    stable = []
    if shared and shared.strip():
        stable.append(f"Shared Rust types (`rust/src/shared.rs`, `use crate::shared::...`):\n```rust\n{shared}\n```")
    if deps:
        stable.append("Modules this one imports (their current Python; a module already ported shows its shim):\n\n"
                      + "\n\n".join(f"`{p}`:\n```python\n{t}\n```" for p, t in deps.items()))
    parts = []
    for f in py_files:
        mod = analysis["modules"][f]
        names = api.get(mod, {})
        sig = "\n".join(api_line(n, d) for n, d in sorted(names.items()))
        parts.append(f"Module `{mod}` (`{f}`), to write as `{rust.rs_path(rust.rs_module(mod))}` plus the shim "
                     f"`{f}`. Names it defines (all must survive, same signatures):\n{sig}\n\n```python\n{sources[f]}\n```")
    if dependents:
        parts.append("Imported by: " + ", ".join(dependents))
    if retry:
        parts.append("Your previous attempt was rejected:\n" + "\n".join(f"- {r}" for r in retry.get("reasons", [])))
        if retry.get("previous"):
            parts.append("Your previous files:\n\n" + "\n\n".join(
                f"```{'rust' if p.endswith('.rs') else 'python'}\n{'//' if p.endswith('.rs') else '#'} file: {p}\n{c}```"
                for p, c in retry["previous"].items()))
        parts.append(EDIT_FORMAT)
    else:
        parts.append(FULL_FORMAT)
    if degraded:
        parts.append(DEGRADED_NOTE)
    return system, ["\n\n".join(stable), "\n\n".join(parts)] if stable else ["\n\n".join(parts)]


def parse_worker_output(text: str, expected: list[str], previous: dict[str, str] | None = None,
                        *, outcomes: dict | None = None) -> tuple[dict[str, str], list[dict], list[str]]:
    return parse_reply(text, expected, previous, langs=LANGS, outcomes=outcomes)


def contract_messages(*, analysis: dict, sources: dict[str, str]) -> tuple[str, str]:
    body = "\n\n".join(f"`{f}`:\n```python\n{t}\n```" for f, t in sources.items())
    return CONTRACT_SYSTEM.format(pyo3=rust.PYO3), f"The package's modules:\n\n{body}"


def parse_contract(text: str) -> str | None:
    files, _, _ = parse_reply(text, [rust.SHARED], None, langs=LANGS)
    return files.get(rust.SHARED)
