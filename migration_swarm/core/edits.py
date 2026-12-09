"""Worker replies, for every pack: fenced code blocks with a `file:` header, and SEARCH/REPLACE edits applied to a
rejected attempt. Language-neutral; a pack names the fence languages it accepts and the file extension each holds."""

from __future__ import annotations

import json
import re

EDIT = re.compile(r"^<<<<<<< SEARCH[ \t]+(\S+)[ \t]*\n(.*?)^=======[ \t]*\n(.*?)^>>>>>>> REPLACE[ \t]*$", re.S | re.M)
MARKER = re.compile(r"^(<<<<<<< |=======[ \t]*$|>>>>>>> )", re.M)
HEADER = re.compile(r"^\s*(?://|#)\s*file:\s*(\S+)\s*\n")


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


def parse_reply(text: str, expected: list[str], previous: dict[str, str] | None = None, *, langs: dict[str, str],
                json_key: str | None = None, outcomes: dict | None = None, header: re.Pattern = HEADER) -> tuple[dict[str, str], list[dict], list[str]]:
    """Returns ({path: content}, items of the ```json block's `json_key` list, problems).

    langs: fence language -> extension of the files it holds (e.g. {"ts": ".ts"}). A block without a `file:` header
    goes to the one expected file of its extension not given otherwise. With `previous` (a rejected attempt),
    SEARCH/REPLACE edits are applied to it; a full block for a file takes precedence over edits."""
    block = re.compile(r"```(" + "|".join(map(re.escape, [*langs, "json"])) + r")[ \t]*\n(.*?)\n```", re.S)
    files: dict[str, str] = {}
    items: list[dict] = []
    problems: list[str] = []
    unnamed: list[tuple[str, str]] = []
    for lang, body in block.findall(text):
        if lang == "json":
            if json_key:
                try:
                    items.extend(json.loads(body).get(json_key, []))
                except (ValueError, AttributeError):
                    problems.append(f"the json block was not valid JSON with a {json_key} list")
            continue
        if EDIT.search(body + "\n"):  # edit blocks wrapped in a fence are edits, not a file
            continue
        m = header.match(body)
        if m:
            files[m.group(1)] = body[m.end():]
        else:
            unnamed.append((lang, body))
    for lang, body in unnamed:
        free = [p for p in expected if p.endswith(langs[lang]) and p not in files]
        if len(free) == 1 and sum(p.endswith(langs[lang]) for p in expected) == 1:
            files[free[0]] = body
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
        if p not in expected:
            problems.append(f"unexpected file `{p}` in reply (you may only write {', '.join(expected)})")
            del files[p]
    for p in expected:
        if p not in files:
            lang = next((k for k, ext in langs.items() if p.endswith(ext)), "code")
            problems.append(f"no ```{lang} block for `{p}` in the reply" + (" (and no edits that applied)" if previous else ""))
    if outcomes is not None:
        for p in expected:
            if p in full_paths:
                outcomes[p] = "full_file"
            elif p in edit_paths:
                outcomes[p] = "applied_edit" if p in files else "rejected_edit"
            else:
                outcomes[p] = "unchanged" if p in files else "no_usable_output"
        for p in edit_paths - set(expected):
            outcomes[p] = "rejected_edit"
    return {p: (c if c.endswith("\n") else c + "\n") for p, c in files.items()}, items, problems


def snippets(text: str, replacements: list[str], around: int = 2, max_lines: int = 60) -> str:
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


def report_problems(reasons: list[str], reported: set[str]) -> str:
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
