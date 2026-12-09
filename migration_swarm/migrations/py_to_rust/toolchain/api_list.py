"""Public API of Python modules, as JSON on stdout (runs inside the container, never on the host).

usage: python api_list.py [--defined-only] module [module ...]

For each module: {name: {kind: callable|class|value, params?, type?, members?}} or {"__error__": "..."}.
--defined-only (the original Python): keep only what the module defines itself, not what it imported.
A migrated module re-exports names from the Rust extension, so it is listed without that filter.
"""

import importlib
import inspect
import json
import sys


def describe(value):
    if isinstance(value, type):
        return {"kind": "class", "exception": issubclass(value, BaseException),
                "members": sorted(n for n in dir(value) if not n.startswith("_"))}
    if callable(value):
        try:
            params = [[p.name, p.kind.name, p.default is not p.empty] for p in inspect.signature(value).parameters.values()]
        except (TypeError, ValueError):
            params = None
        return {"kind": "callable", "params": params}
    return {"kind": "value", "type": type(value).__name__}


def listing(name, defined_only):
    module = importlib.import_module(name)
    names = getattr(module, "__all__", None)
    names = list(names) if names is not None else [n for n in vars(module) if not n.startswith("_")]
    out = {}
    for n in names:
        if not hasattr(module, n):
            out[n] = {"kind": "missing"}
            continue
        v = getattr(module, n)
        if inspect.ismodule(v):
            continue
        if defined_only and getattr(v, "__module__", name) not in (name, None) and (callable(v) or isinstance(v, type)):
            continue  # imported from elsewhere (typing, stdlib, a sibling module)
        if defined_only and type(v).__module__ == "typing":
            continue
        out[n] = describe(v)
    return out


def main(argv):
    defined_only = "--defined-only" in argv
    result = {}
    for name in [a for a in argv if not a.startswith("--")]:
        try:
            result[name] = listing(name, defined_only)
        except BaseException as e:  # noqa: BLE001 - report import failures of any kind
            result[name] = {"__error__": f"{type(e).__name__}: {e}"[:2000]}
    print("MSW_API " + json.dumps(result))


if __name__ == "__main__":
    main(sys.argv[1:])
