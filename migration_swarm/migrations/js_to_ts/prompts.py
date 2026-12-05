"""Prompts and response parsing for js-to-ts workers and the shared-types steward."""

from __future__ import annotations

import json
import re

MODULE_RULES = {
    "cjs": """This package is CommonJS and must stay CommonJS at runtime. Convert module syntax so the emitted JavaScript is identical:
- `const x = require('./x')` -> `import x = require('./x')` (also for npm packages and node builtins).
- `const { a, b } = require('./x')` -> `const { a, b } = require('./x') as typeof import('./x')` (identical emit; not counted as a cast).
- `module.exports = X` -> `export = X`. Never combine `export =` with other `export` statements.
- `exports.name = value` / `module.exports.name = value` (and no `module.exports =`) -> `export const name = value` or `export function name(...)`.
- Keep every require path exactly as written.
Example (JavaScript -> TypeScript, identical compiled output):
```js
const { domEach, isTag } = require('../utils');
const select = require('cheerio-select');
exports.closest = function (selector) { return domEach(this, isTag); };
```
```ts
const { domEach, isTag } = require('../utils') as typeof import('../utils');
import select = require('cheerio-select');
export const closest = function (this: Cheerio, selector?: string): Cheerio { return domEach(this, isTag); };
```""",
    "esm-node": """This package is native ESM ("type": "module"). Keep every import/export statement and specifier exactly as written, including the `.js` extension on relative imports (it resolves to the .ts file). Use `import type` for type-only imports.""",
    "esm-bundled": """This package uses ESM syntax compiled by babel. Keep every import/export statement and specifier exactly as written (extensionless relative imports are fine). Use `import type` for type-only imports.""",
}

WORKER_SYSTEM = """You convert JavaScript modules to strict TypeScript, one module (or one import cycle) at a time. A deterministic judge checks your output; follow every rule.

1. Runtime behaviour must not change. Only add types. Do not change logic, control flow, values, strings, error messages, export shapes or statement order, and do not delete code. Never rename an identifier, never introduce a new variable or helper, and never change how a value is obtained (keep each `require`, destructuring and property access as it is). The judge compiles your TypeScript and compares the emitted JavaScript token by token with the original; any removed or altered runtime token is rejected.
2. `tsc` with `strict: true` must report zero errors in your file. Forbidden: `any` (explicit, or implicit from a missing annotation), `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `as unknown as`. Use `as` casts and non-null `!` sparingly (a few per file at most). Prefer precise types, interfaces, generics, overloads, `unknown` with narrowing, and type predicates.
3. Module syntax:
{module_rules}
4. Only import type names that exist: for npm packages, use the exported names listed in the request (taken from the installed type declarations); if a name you want is not listed, derive the type instead (`ReturnType<typeof fn>`, `Parameters<...>`, indexed access) or declare a local interface. Types of other project modules are given as declarations. Reuse them via `import type`; do not redeclare them. The declarations of not-yet-migrated modules are inferred from JavaScript and may be loose; type your side precisely anyway.
5. If a type is shared by several modules and does not exist yet, declare it locally and also request it from the shared-types steward (it will be added to `{shared_path}` for later modules).
6. Keep comments and JSDoc. You may turn JSDoc types into TypeScript types.
7. Old-style constructor functions with prototype methods (`function Foo() {{...}}` plus `Foo.prototype.bar = function () {{...}}`, `Foo.prototype = {{...}}` or `inherits(Foo, Base, {{...}})`) stay functions; converting them to a class changes the emitted JavaScript. Declare `interface Foo {{ ... }}` with the same name (it merges with the function) listing every field and method used on `this`, and give the constructor and every prototype method a `this: Foo` first parameter (`this` parameters are erased). Never type `this` as `any`: a guard like `if (!(this instanceof Foo))` then narrows `this` to `{{}}`. This applies only to functions: a real `class` is typed with class members, never with a same-named interface (merging one into an exported class fails with TS2652), and a class `constructor` cannot have a `this` parameter. The inferred declarations of this file list the instance shape TypeScript sees."""

FULL_FORMAT = """Reply with exactly this format and nothing else:
```ts
// file: <path of the .ts file>
<complete file content>
```
(one such block per file when you are given several files), then optionally:
```json
{"shared_type_requests": [{"name": "Name", "definition": "export interface Name { ... }", "reason": "why it is shared"}]}
```"""

EDIT_FORMAT = """Edit the supplied TypeScript draft: one block per change,

<<<<<<< SEARCH <path of the .ts file>
<lines copied exactly from the supplied draft>
=======
<the replacement lines>
>>>>>>> REPLACE

Each SEARCH text must match the supplied draft exactly (same indentation) and occur exactly once in that
file; include a line or two of context to make it unique. Every change you need must be in an edit. If the
file needs extensive changes, return the complete file as a ```ts block instead. The optional ```json
shared_type_requests block may follow either way."""

EDIT_ONLY_FORMAT = EDIT_FORMAT.replace(
    "If the\nfile needs extensive changes, return the complete file as a ```ts block instead.",
    "Do NOT return the complete file: it is too large and the\nreply would be cut off at the output limit. Make every change as an edit, even many edits.")
EDIT_ONLY_LINES = 200  # drafts longer than this must be edited, not rewritten (whole rewrites were cut off on yup)

DEGRADED_NOTE = """FINAL ATTEMPT (degraded mode): earlier attempts failed. You may now use explicit `any`, `as` casts and non-null assertions where a precise type is impractical. Still forbidden: `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, and any runtime change."""

STEWARD_SYSTEM = """You maintain one shared TypeScript type file used across a codebase that is being migrated from JavaScript. Workers request shared types; you merge the requests into the file.

Rules:
- The file must contain only type-level declarations: `export interface`, `export type`, and `import type`. No runtime code: no values, functions, classes, enums or `const`.
- Deduplicate: if two requests describe the same concept, keep one well-named declaration. Do not rename or remove declarations already in the file (other modules import them); you may widen them compatibly.
- Types must compile under `strict: true` without `any`.

Reply with exactly one block:
```ts
// file: {path}
<complete file content>
```"""


CONTRACT_SYSTEM = """You design the shared TypeScript types for a JavaScript codebase that cheap worker models are about to migrate to strict TypeScript, one file each, in parallel. They will import your file, so cross-file types stay consistent (one name per concept, no two incompatible types for the same data).

Write `{path}` with the domain types more than one module uses: the central data types (e.g. node/element/document types), option objects, callback and handler signatures, and the type of the main exported objects. Prefer re-exporting or aliasing the types the npm packages already declare (`export type {{ Node }} from "pkg"`, `export type X = import("pkg").Y`) over redefining them. Where the package ships hand-written declarations, follow their names and shapes. Keep it small: only types more than one module needs.

Rules:
- Only type-level declarations: `export interface`, `export type`, `import type`, `export type {{ ... }} from`. No runtime code.
- Must compile under `strict: true` without `any`.

Reply with exactly one block:
```ts
// file: {path}
<complete file content>
```"""


def contract_messages(*, path: str, declarations: dict[str, str], npm: dict[str, dict] | None,
                      package_types: dict | None) -> tuple[str, str]:
    parts = ["Declarations of every module, as TypeScript infers them from the JavaScript (JSDoc included):"]
    parts += [f"```ts\n// declarations of: {p}\n{d}\n```" for p, d in declarations.items()]
    if npm:
        parts.append("npm packages the code imports (exported type names):\n" + "\n".join(
            f"- {p}: types: {', '.join(e.get('types', [])[:150]) or '(none)'}" for p, e in sorted(npm.items())
            if not e.get("unresolved")))
    if package_types:
        parts.append(f"The package's hand-written public declarations (`{package_types['path']}`):\n```ts\n"
                     f"{package_types['text']}\n```")
    return CONTRACT_SYSTEM.format(path=path), "\n\n".join(parts)


def ts_name(js: str) -> str:
    return re.sub(r"\.(c|m)?js$", lambda m: f".{m.group(1) or ''}ts", js)


def shared_import(module_path: str, shared_path: str, style: str) -> str:
    """The import specifier of the shared types file from one module, e.g. './__msw_shared_types__' from src/a.js and
    '../__msw_shared_types__' from src/util/b.js. Workers guessed it (and a brief once dictated one path for every
    file), and each wrong guess cost an attempt (TS2307)."""
    import posixpath
    rel = posixpath.relpath(re.sub(r"\.(c|m)?ts$", "", shared_path), posixpath.dirname(module_path) or ".")
    rel = rel if rel.startswith(".") else "./" + rel
    return rel + (".js" if style == "esm-node" else "")


def worker_messages(*, style: str, shared_path: str, files: dict[str, str], deps_dts: dict[str, str],
                    shared_types: str | None, dependents: list[str], retry: dict | None, degraded: bool,
                    npm: dict[str, dict] | None = None, package_types: dict | None = None,
                    own_dts: dict[str, str] | None = None) -> tuple[str, list[str]]:
    system = WORKER_SYSTEM.format(module_rules=MODULE_RULES[style], shared_path=shared_path)
    parts = []
    targets = ", ".join(f"`{f}` -> `{ts_name(f)}`" for f in files)
    parts.append(f"Convert {targets}." + (" These files import each other (an import cycle); convert them together." if len(files) > 1 else ""))
    for path, src in files.items():
        parts.append(f"Original JavaScript:\n```js\n// file: {path}\n{src}\n```")
    if own_dts:
        parts.append("How TypeScript sees this file today: declarations inferred from the JavaScript (loose; use them "
                     "for the shape of instances and exports, then type precisely):")
        for path, dts in own_dts.items():
            parts.append(f"```ts\n// inferred declarations of: {path}\n{dts}\n```")
    if deps_dts:
        parts.append("Declarations of the project modules it imports:")
        for path, dts in deps_dts.items():
            parts.append(f"```ts\n// declarations of: {path}\n{dts}\n```")
    if npm:
        lines = []
        for pkg, e in sorted(npm.items()):
            if e.get("unresolved"):
                lines.append(f"- {pkg}@{e.get('version')}: no type declarations (type what you use locally)")
            else:
                lines.append(f"- {pkg}@{e.get('version')}: types: {', '.join(e['types'][:120]) or '(none)'}; "
                             f"values (classes here are also types): {', '.join(e['values'][:120]) or '(none)'}")
        parts.append("npm packages this code imports (installed version, exported names from their type declarations):\n" + "\n".join(lines))
    if package_types:
        parts.append(f"The package's hand-written public type declarations (`{package_types['path']}`). Where they "
                     f"describe this code, use the same type names and signatures:\n```ts\n{package_types['text']}\n```")
    if shared_types:
        spec = shared_import(next(iter(files)), shared_path, style)
        parts.append(f"Shared types file `{shared_path}`. From this module import it exactly as "
                     f"`import type {{ ... }} from '{spec}';` (that path is computed for this file; do not change it):"
                     f"\n```ts\n{shared_types}\n```")
    if dependents:
        parts.append("Modules that import this one (keep the exported API compatible): " + ", ".join(dependents[:30]))
    stable = len(parts)  # everything above is the same on every attempt: cached across retries
    if retry:
        parts.append("Compiler-inferred starting draft. Finish the migration and address the diagnostics below."
                     if retry.get("inferred") else "Your previous attempt was REJECTED by the judge. Fix every problem below.")
        parts.append("Diagnostics and feedback:\n" + "\n".join(f"- {r}" for r in retry["reasons"]))
        if retry.get("previous"):
            prev = "\n".join(f"```ts\n// file: {p}\n{c}\n```" for p, c in retry["previous"].items())
            parts.append("Draft to edit:\n" + prev)
    prev = (retry or {}).get("previous") or {}
    large = any(c.count("\n") > EDIT_ONLY_LINES for c in prev.values())
    system += "\n\n" + (EDIT_ONLY_FORMAT if large else EDIT_FORMAT if prev else FULL_FORMAT)
    if degraded:
        parts.append(DEGRADED_NOTE)
    return system, ["\n\n".join(parts[:stable]), "\n\n".join(parts[stable:])]


def steward_messages(*, path: str, current: str | None, requests: list[dict], retry_reasons: list[str] | None) -> tuple[str, str]:
    parts = [f"Current content of `{path}`:\n```ts\n{current or '// (empty)'}\n```",
             "Requests from workers:\n```json\n" + json.dumps(requests, indent=1) + "\n```"]
    if retry_reasons:
        parts.append("Your previous version was rejected:\n" + "\n".join(f"- {r}" for r in retry_reasons))
    return STEWARD_SYSTEM.format(path=path), "\n\n".join(parts)


BLOCK = re.compile(r"```(ts|typescript|json)[ \t]*\n(.*?)\n```", re.S)
HEADER = re.compile(r"^\s*//\s*file:\s*(\S+)\s*\n")


EDIT = re.compile(r"^<<<<<<< SEARCH[ \t]+(\S+)[ \t]*\n(.*?)^=======[ \t]*\n(.*?)^>>>>>>> REPLACE[ \t]*$", re.S | re.M)


def _fuzzy_span(text: str, search: str) -> tuple[int, int] | None:
    """Unique run of whole lines equal to `search` ignoring each line's leading/trailing whitespace -> char span."""
    want = [ln.strip() for ln in search.strip("\n").split("\n")]
    lines = text.split("\n")
    starts = [0]
    for ln in lines:
        starts.append(starts[-1] + len(ln) + 1)
    hits = [i for i in range(len(lines) - len(want) + 1) if [ln.strip() for ln in lines[i:i + len(want)]] == want]
    if len(hits) != 1:
        return None
    i = hits[0]
    return starts[i], starts[i + len(want)] - 1


MARKER = re.compile(r"^(<<<<<<< |=======[ \t]*$|>>>>>>> )", re.M)


def apply_edits(text: str, previous: dict[str, str], problems: list[str]) -> dict[str, str]:
    """Apply SEARCH/REPLACE blocks to the previous attempt (exact match, else a unique whitespace-insensitive
    line match). Edits that don't apply are reported; a file keeps the edits that did apply and is judged as is,
    and is dropped only if none of its edits applied."""
    out = dict(previous)
    failed: set[str] = set()
    applied: set[str] = set()
    for n, (path, search, replace) in enumerate(EDIT.findall(text), 1):
        if MARKER.search(search) or MARKER.search(replace):  # e.g. two ======= lines: the rest would land in the file
            problems.append(f"edit {n} for `{path}` is malformed (a SEARCH/REPLACE block must have exactly one "
                            "`=======` line); it was not applied")
            failed.add(path)
            continue
        if path not in out:
            problems.append(f"edit {n}: `{path}` is not one of your files ({', '.join(out)})")
            continue
        hits = out[path].count(search) if search.strip() else 0
        if hits == 1:
            out[path] = out[path].replace(search, replace, 1)
        elif hits == 0 and search.strip() and (span := _fuzzy_span(out[path], search)):
            out[path] = out[path][:span[0]] + replace.rstrip("\n") + out[path][span[1]:]
        else:
            what = "is empty" if not search.strip() else "was not found in" if hits == 0 else f"matches {hits} places in"
            problems.append(f"edit {n} for `{path}`: the SEARCH text {what} your previous attempt, so it was not "
                            f"applied (first line: `{search.splitlines()[0][:100] if search.strip() else ''}`)")
            failed.add(path)
            continue
        applied.add(path)
    return {p: c for p, c in out.items() if p not in failed - applied}


def parse_worker_output(text: str, expected: list[str], previous: dict[str, str] | None = None,
                        *, outcomes: dict | None = None) -> tuple[dict[str, str], list[dict], list[str]]:
    """Returns ({ts_path: content}, shared_type_requests, problems). With `previous` (a rejected attempt),
    SEARCH/REPLACE edits are applied to it; a full ```ts block for a file takes precedence over edits."""
    files: dict[str, str] = {}
    requests: list[dict] = []
    problems: list[str] = []
    expected_ts = [ts_name(f) for f in expected]
    unnamed: list[str] = []
    for lang, body in BLOCK.findall(text):
        if lang == "json":
            try:
                requests.extend(json.loads(body).get("shared_type_requests", []))
            except (ValueError, AttributeError):
                problems.append("the json block was not valid JSON with a shared_type_requests list")
            continue
        if EDIT.search(body + "\n"):  # edit blocks wrapped in a fence are edits, not a file
            continue
        m = HEADER.match(body)
        if m:
            path = m.group(1)
            files[path] = body[m.end():]
        else:
            unnamed.append(body)
    if unnamed and len(expected_ts) == 1 and expected_ts[0] not in files:
        files[expected_ts[0]] = unnamed[0]
    full_paths = set(files)
    edit_paths = {m[0] for m in EDIT.findall(text)}
    if previous and edit_paths:
        edited = apply_edits(text, previous, problems)
        files = {**{p: c for p, c in edited.items() if p not in files}, **files}
    for p in list(files):
        if MARKER.search(files[p]):  # safety net: edit or merge markers must never reach a draft
            problems.append(f"`{p}` contains SEARCH/REPLACE or merge markers (`<<<<<<<`, `=======`, `>>>>>>>`); "
                            "it was not used")
            del files[p]
            continue
        if p not in expected_ts:
            problems.append(f"unexpected file `{p}` in reply (you may only write {', '.join(expected_ts)})")
            del files[p]
    for p in expected_ts:
        if p not in files:
            problems.append(f"no ```ts block for `{p}` in the reply" + (" (and no edits that applied)" if previous else ""))
    if outcomes is not None:
        for p in expected_ts:
            if p in full_paths:
                outcomes[p] = "full_file"
            elif p in edit_paths:
                outcomes[p] = "applied_edit" if p in files else "rejected_edit"
            else:
                outcomes[p] = "unchanged" if p in files else "no_usable_output"
        for p in edit_paths - set(expected_ts):
            outcomes[p] = "rejected_edit"
    return {p: (c if c.endswith("\n") else c + "\n") for p, c in files.items()}, requests, problems


def parse_steward_output(text: str, path: str) -> str | None:
    for lang, body in BLOCK.findall(text):
        if lang != "json":
            m = HEADER.match(body)
            return body[m.end():] if m else body
    return None
