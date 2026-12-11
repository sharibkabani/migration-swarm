#!/usr/bin/env python3
"""Self-check for an agent doing the py-to-rust benchmark, run inside its container on /work. It runs what the
evaluator scores (evaluate.score), with the same code: regenerate lib.rs, build the crate, run the unchanged tests
with the extension in place, compare every module's public API with the original, scan for escapes.
Usage: python3 /opt/msw-run/check.py"""

import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, "/opt/msw-engine")
from migration_swarm.core.testresults import TestResult, parse  # noqa: E402
from migration_swarm.migrations.py_to_rust import rust  # noqa: E402
from migration_swarm.migrations.py_to_rust.judge import api_reasons, rs_for  # noqa: E402

W = "/work"
cfg = json.load(open("/opt/msw-run/check.json"))
a, budgets = cfg["analysis"], cfg["budgets"]
problems = 0


def say(line: str) -> None:
    global problems
    problems += 1
    print(line)


# 1. lib.rs from the modules that have Rust, then the build
src = f"{W}/{rust.CRATE}/src"
ported = [f for f in a["files"] if os.path.exists(f"{W}/{rs_for(a, f)}")]
names = [rust.rs_module(a["modules"][f]) for f in ported]
has = [n for n in names if re.search(r"\bfn\s+register\b", open(f"{src}/{n}.rs").read())]
open(f"{src}/lib.rs", "w").write(rust.lib_rs(names, os.path.exists(f"{src}/shared.rs"), has))
for n in sorted(set(names) - set(has)):
    say(f"rust/src/{n}.rs: no `pub fn register` (the module is compiled but not registered)")
b = subprocess.run("cargo build --offline --message-format=short", shell=True, cwd=f"{W}/{rust.CRATE}",
                   capture_output=True, text=True, env={**os.environ, "CARGO_TARGET_DIR": "/tmp/msw-target"})
if b.returncode != 0:
    print("BUILD FAILED:\n" + "\n".join(ln for ln in (b.stdout + b.stderr).splitlines() if "error" in ln)[:6000])
    sys.exit(1)
shutil.copy(f"/tmp/msw-target/debug/lib{rust.LIB}.so", f"{W}/{cfg['so_path']}")
print(f"build ok: {len(ported)} of {len(a['files'])} modules have Rust")

# 2. the unchanged tests
t = subprocess.run(cfg["test"], shell=True, cwd=W, capture_output=True, text=True)
tests, base = parse("pytest", t.stdout + t.stderr, t.returncode == 0), TestResult(**cfg["baseline"])
if tests.no_worse_than(base):
    print(f"tests ok: {tests.passed} passed (baseline {base.passed})")
else:
    say(f"TESTS REGRESSED: {tests.passed} passed (baseline {base.passed}), {tests.failed} failed; failing: "
        f"{', '.join(tests.failing[:30])}\n{tests.tail[-2500:]}")

# 3. the public API, against the original
py = f"{W}/.venv/bin/python" if os.path.exists(f"{W}/.venv/bin/python") else "python3"
mods = [a["modules"][f] for f in a["files"]]
api_cmd = [py, "/opt/msw-engine/migration_swarm/migrations/py_to_rust/toolchain/api_list.py", *mods]
r = subprocess.run(api_cmd, cwd=W, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": ":".join(cfg["import_roots"])})
line = next((ln for ln in r.stdout.splitlines() if ln.startswith("MSW_API ")), None)
api = json.loads(line[len("MSW_API "):]) if line else {}
for f in a["files"]:
    for p in api_reasons(cfg["api"].get(a["modules"][f], {}), api.get(a["modules"][f], {"__error__": r.stderr[-500:]})):
        say(f"{f}: API: {p}")

# 4. escapes, per module
for f in a["files"]:
    shim = rust.scan_shim(open(f"{W}/{f}").read())[0]
    rs = f"{W}/{rs_for(a, f)}"
    rs_scan = rust.scan_rust(open(rs).read(), a["packages"])[0] if os.path.exists(rs) else {}
    if not os.path.exists(rs):
        say(f"{f}: not ported yet (no {rs_for(a, f)})")
    for k in rust.ESCAPE_KEYS:
        n, cap = shim.get(k, 0) + rs_scan.get(k, 0), 0 if k in ("py_eval", "unsafe") else budgets.get(k, 0)
        if n > cap:
            say(f"{f}: {k} = {n} (allowed {cap})")

print("ALL CHECKS PASS" if problems == 0 else f"{problems} problem(s)")
