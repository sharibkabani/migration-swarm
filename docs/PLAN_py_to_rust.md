# Plan: `py-to-rust` pack

**Status (2026-12-08):** the pack is built (`migration_swarm/migrations/py_to_rust/`): analyzer, setup (toolchain
image with Rust 1.99, crate skeleton with PyO3 0.30.1, baseline, gate, original API), judge (cargo build, API
parity, escape scan, tests with bisection, protected files), workers and contract prompts, tail-agent tools,
finalize. Tests: `tests/test_py_to_rust_e2e.py` runs the whole graph with a mocked model on
`tests/fixtures/pyrepo` (3 modules, shared mutable state, a Python exception raised from Rust, a cross-module Rust
call), including a worker rejected for `py.run` and a tail agent finishing a unit through the real tools. Dry run on
inflection (no model): baseline 455/455, gate ok, 15 API names recorded. Not yet run with a real model. Decisions
below were taken at their recommended defaults. Eval harness hooks and jellyfish's `fixtures_from` in run setup are
still to do.

Goal: move a pure-Python library's logic into Rust **in place**. Each Python module becomes a Rust module in one
PyO3 extension crate, and the `.py` file shrinks to a shim that re-exports it. The package's import path and
public API stay the same, so **its own unchanged pytest suite is the oracle at every step**, and a half-migrated
repo always builds and runs. That is the property js-to-ts depends on (allowJs keeps a mixed tree working).

A standalone Rust crate with no Python was considered and rejected for now. Its tests would have to be
translated too, so the model would write its own judge.

## How it maps onto the core

| core step | js-to-ts today | py-to-rust |
|---|---|---|
| analyze | dependency-cruiser import graph | Python `import` graph from `ast` (parsing only, nothing executes, so it may run on the host). One unit per module; import cycles become one unit (SCC). Leaves first, so Rust rarely calls back into not-yet-migrated Python |
| setup | tsconfig, `@types`, baseline tests, shadow build | a crate skeleton at `rust/` (`Cargo.toml` with pinned pyo3 and an allowlist of crates, an empty `lib.rs`), `cargo fetch` with network into the cache volume, a build of the empty crate, then baseline tests; gate: the suite passes with the empty extension installed |
| **contract** (strong model, up front) | shared types file | `rust/src/shared.rs`: the Python exception classes the package raises (imported from their Python module, see "What stays Python"), shared enums/structs (tokens, AST nodes), conversion helpers |
| triage | hard units, guidance | hard units: classes that tests subclass or `isinstance`-check, modules with heavy dynamic features (`__getattr__`, metaclasses, `eval`), user callbacks. Guidance: ownership, `PyResult` error mapping, regex flavour |
| workers (cheap model) | one `.js` → `.ts` | one module → `rust/src/<mod>.rs` plus the rewritten `<mod>.py` shim. The core regenerates `lib.rs` (`mod` lines and `#[pymodule]` registration) from accepted units, so no LLM edits it |
| judge | strict tsc, escape budgets, emitted-JS drift, tests | (1) `cargo build --offline` and clippy, errors fed back exactly like tsc's; (2) **API parity**: the original and migrated module export the same names, kinds and signatures (`inspect` in the container); (3) escape budgets (below); (4) the suite on an overlay of the built `.so` and the shims, failures bisected to units as today; (5) test files byte-identical |
| tail agent / polish | same | same tools; `check()` runs cargo and the API parity check |
| finalize | full tsc + tests, commit | full release build, full suite, commit to the branch (Cargo.lock included) |

### Build mechanics
- One crate per repo (cdylib, `pyo3` with `extension-module` and `abi3-py38`), built with plain `cargo build`;
  the `.so` is copied to `<pkg>/_native.abi3.so`. No maturin and no install of the package. The manifest's test
  commands import the package from the tree (`PYTHONPATH`), so the ephemeral test copy and overlays test the
  migrated code and not an install.
- Image `msw-py-rust:<python>` = the repo's Python image + rustup with a pinned toolchain + clippy, built once by
  the pack (`sandbox.image_exists` / a new `sandbox.ensure_image`). `CARGO_HOME=/cache/cargo` in the cache volume.
  The judge builds with `--offline` and no network; `target/` lives in the run dir so rebuilds are incremental
  (cold pyo3 build about 40 s, incremental about 5 to 15 s; to be measured in setup).
- Crates beyond the allowlist (pyo3, regex, fancy-regex, once_cell, smallvec, ...) go through the existing config
  agent (`config_task` / `config_check`), which runs `cargo fetch` with network.

## What stays Python (by rule, not by model choice)
- Exception classes, and any class that tests subclass or check with `isinstance` against a Python base. Rust raises
  them by importing them once (`GILOnceCell`). This is a sanctioned callback and does not count against budgets.
- Test files, `conftest.py`, fixtures: protected and hash-checked.
- `__init__.py` re-exports and `__all__`; `__version__`; CLI entry points that only parse arguments.

## Escape keys (the cheat detector)

| key | counts | default |
|---|---|---|
| `py_eval` | `py.run`, `py.eval`, `PyModule::from_code`, embedded Python source | **rejecting, 0** (the `ts-nocheck` of this migration) |
| `py_logic_kept` | Python statements left in a shim beyond imports, re-exports, `__all__`, docstrings, and the classes allowed above | budgeted |
| `py_callback` | Rust calling Python: `import`, `getattr`, `call*` on objects outside the sanctioned list (exceptions, datetime, Decimal, user callbacks the API takes) | budgeted |
| `unwrap` | `.unwrap()`, `.expect()`, `panic!`, `todo!`, `unimplemented!` outside tests (a panic is a `PanicException`, not the Python error the tests expect) | budgeted |
| `unsafe` | `unsafe` blocks | 0 |
| `lint_allow` | `#[allow(...)]`, clippy warnings | budgeted |

Degraded mode lifts `py_logic_kept` and `py_callback`, so a unit can land as a partial port with most logic in
Rust. Polish then tightens it, as today.

## Metrics (the eval harness reuses evaluate.py's shape)
- **success** = tests_equal AND no test violations AND every source module has Rust behind it AND a clean
  build AND zero rejecting escapes.
- `rust_share`: share of the source's Python statements that now live in Rust (from the shims' `py_logic_kept`).
- escapes per kLOC; cost, wall time, retries, escalations, degraded units, as today.
- **ground truth** (jellyfish only): API parity of the migrated package against the maintainers' v1.0.0 (names and
  signatures of the public functions), and whether the same functions moved to Rust.
- speed: a microbenchmark of each repo's hot path before and after, **reported but not part of success** (a
  faithful port of sortedcontainers may well be slower; that is a finding, not a failure).
- baselines: Claude Code with the same task and budget, as for js-to-ts. No ts-migrate equivalent exists.

## Benchmark (`benchmarks/py_to_rust/manifest.yaml`, verified by `scripts/verify_benchmark.py`)

Eight pure-Python libraries, 189 to 3,009 LOC, with self-contained pytest suites, pinned at release tags at least
two weeks old. Each was verified in Docker (`benchmarks/py_to_rust/verification.json`, 2026-12-06): install, then the suite
twice with no network, same counts both times.

| repo | LOC | modules | tests | why it is in the set |
|---|---:|---:|---:|---|
| inflection | 189 | 1 | 455 | smoke test; look-around regexes (`regex` crate lacks them) |
| jellyfish | 618 | 3 | 167 | **ground truth**: the maintainers' own PyO3 port (0.10.0 → v1.0.0) |
| tomli | 730 | 4 | 17 (each loops over the toml-test corpus) | one hot parser module; a user `parse_float` callback |
| semver | 761 | 7 | 536 | a class tests subclass, operators, a CLI |
| isodate | 792 | 10 | 280 | builds stdlib `datetime` / `tzinfo` objects, pickling |
| jmespath | 1,421 | 8 | 991 | lexer, Pratt parser, interpreter, custom-function subclass API |
| sortedcontainers | 1,532 | 4 | 297 | arbitrary Python objects ordered by Python comparison; a test of when not to migrate |
| sqlparse | 3,009 | 21 | 537 | largest; a public token class hierarchy tests inspect |

Benchmark rules worth knowing (all in the manifest): the venv lives in the repo and the package is not installed;
pytest-cov and `--doctest-modules` are dropped (docstrings move into Rust; `docs/*.rst` doctests stay).
jellyfish's fixtures came from a submodule whose repository was deleted, so they are restored from the
maintainers' 2024 snapshot (`fixtures_from`; the pinned Python passes all of it), and its C twin (also a deleted
submodule) is filtered out with `-k`.

## Core changes needed
Small, and in the core because they are not pack knowledge:
1. `sandbox.ensure_image(tag, dockerfile)`: build a pack's image once (js-to-ts uses stock node images).
2. Cargo cache directory in the shared cache volume (`/cache/cargo`), next to npm, yarn and pip (pip is done).
3. Eval prep applies the manifest's `fixtures_from`, as `verify_benchmark.py` now does.
4. Worker output: a unit produces two files with different languages (`.rs` and `.py`). `parse_worker_output` is
   already a pack hook, so this is likely pack-only; to confirm.

## Phases
1. **Pack skeleton on inflection** (no LLM): analyzer, setup (image, crate skeleton, baseline, gate), judge (cargo,
   API parity, escape counter, tests), finalize, unit tests with a fixture repo (as `tests/fixtures/protorepo`)
   and a hand-written Rust port, proving that the judge accepts a correct port and rejects each escape.
2. **Workers and contract** on inflection and jellyfish (one paid run each, on the plan, asked first).
3. **Tail agent tools** (`check()` = cargo + parity + tests), triage rules for "stays Python".
4. **Eval harness** (`rust_share`, GT parity for jellyfish, speed), then the full 8-repo run against Claude Code.

## Decisions needed from you
1. **Partial ports:** may a unit finish as degraded with some logic left in Python (counted by `py_logic_kept`,
   capped by `rust_share` in the report), or must every module be fully Rust to count as migrated?
   Recommendation: **allow degraded, report rust_share; success requires 100%**, as js-to-ts does with `any`.
2. **Speed:** report only (recommended), or make "not slower than Python" part of success?
3. **Python version:** one image, Python 3.12 for every repo (recommended), or each repo's own?
