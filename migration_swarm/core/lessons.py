"""Lessons that carry over between runs of the same migration (the "improves over time" idea of persistent agents:
compact past runs into memory the next run starts from).

After a run, the strong model turns the judge's rejection reasons into a short list of general rules for this
migration (toolchain API changes, idioms that fail the checks), merged with the rules already kept. Workers and the
tail agent get the list with their guidance. It is a plain Markdown file per migration under the user's
migration-swarm home, so it can be read, edited or deleted.
"""

from __future__ import annotations

from migration_swarm.core import runs

MAX_CHARS = 3000

SYSTEM = """You keep a short list of lessons for a code-migration tool: rules that help the next run of the same migration ({migration}) on any repository. You get the current list and the reasons a deterministic judge rejected attempts in the latest run.

Write rules that generalize: API changes in the toolchain, idioms that fail to build or fail the checks, patterns that work. Leave out anything specific to one repository (its file, function or variable names). Merge duplicates, keep the rules that still hold, drop ones the evidence contradicts. At most 15 bullets, one line each, imperative. Reply with the bullets only.

The workers already get the instructions below. A lesson must never contradict them (they are what the judge enforces) or repeat them; drop any current lesson that does."""


def path(migration: str):
    return runs.HOME_DIR / "lessons" / f"{migration}.md"


def read(migration: str) -> str:
    p = path(migration)
    return p.read_text()[:MAX_CHARS] if p.exists() else ""


def evidence(units: dict, limit_chars: int = 12000) -> str:
    """Rejection reasons from this run, most frequent first, without line numbers (so repeats group)."""
    import re
    from collections import Counter
    seen = Counter(re.sub(r":\d+(:\d+)?", "", r)[:300]
                   for u in units.values() for h in u.get("history", []) for r in h.get("reasons", []))
    out, used = [], 0
    for r, n in seen.most_common():
        line = f"- ({n}x) {r}"
        if used + len(line) > limit_chars:
            break
        out.append(line)
        used += len(line)
    return "\n".join(out)


async def update(ctx, units: dict, instructions=lambda: "") -> None:
    """One strong-model call after the run; a failure only means no update. instructions() returns the workers'
    system prompt, so no lesson contradicts it (jmespath 12-09: "define exceptions in Rust" against the rule that
    they stay Python)."""
    ev = evidence(units)
    if not ev:
        return
    try:
        instructions = instructions()
        r = await ctx.llm.complete("steward", SYSTEM.format(migration=ctx.migration) + f"\n\n<instructions>\n{instructions}\n</instructions>",
                                   f"Current lessons:\n{read(ctx.migration) or '(none)'}\n\nRejections in the latest run:\n{ev}",
                                   key="__lessons__")
    except Exception as e:  # including the budget: lessons are never worth failing a run
        ctx.log(f"lessons: not updated ({type(e).__name__})")
        return
    text = r.text.strip()
    if text.startswith("-"):
        p = path(ctx.migration)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text[:MAX_CHARS] + "\n")
        ctx.log(f"lessons: {text.count(chr(10)) + 1} rules kept in {p}")
