"""Randomized invariants for SEARCH/REPLACE edits (stdlib random, seeded; in the style of parso's diff fuzzer).
Each case is a random file and a random mix of exact, whitespace-shifted, ambiguous, missing and malformed edits."""

import random

from migration_swarm.migrations.js_to_ts.prompts import MARKER, parse_worker_output

VOCAB = ["const a = 1;", "let b = a + 1;", "return b;", "}", "function f(x) {", "  if (x) {", "    x++;", "  }",
         "export default f;", "// note", "a.b = c;", "return b;"]  # duplicates make ambiguous searches likely


def block(path, search, replace, malformed=False):
    mid = "=======\n" + ("=======\n" if malformed else "")
    return f"<<<<<<< SEARCH {path}\n{search}{mid}{replace}>>>>>>> REPLACE\n"


def reference(text, edits):
    """Exact-match semantics only, used when every edit is a well-formed exact unique match."""
    for search, replace in edits:
        assert text.count(search) == 1
        text = text.replace(search, replace, 1)
    return text


def test_random_edits_keep_the_invariants():
    rng = random.Random(1234)
    path = "lib/a.ts"
    for _ in range(500):
        lines = [rng.choice(VOCAB) for _ in range(rng.randint(3, 25))]
        text = "\n".join(lines) + "\n"
        edits, reply, all_exact = [], "", True
        current = text
        for n in range(rng.randint(1, 4)):
            kind = rng.choice(["exact", "exact", "indent", "missing", "malformed"])
            i = rng.randrange(len(lines))
            span = lines[i:i + rng.randint(1, 3)]
            search = "\n".join(span) + "\n"
            replace = rng.choice(["", "const z: number = 2;\n", search.replace(";", ": T;")])
            if kind == "indent":
                search = "\n".join("  " + s for s in span) + "\n"
            if kind == "missing":
                search = "not in the file();\n"
            reply += block(path, search, replace, malformed=kind == "malformed")
            ok = kind == "exact" and current.count(search) == 1
            all_exact &= ok
            if ok:
                edits.append((search, replace))
                current = current.replace(search, replace, 1)
        out, _, problems = parse_worker_output(reply, ["lib/a.js"], {path: text})
        # 1. never markers in a draft, and only the unit's own file
        assert set(out) <= {path} and not any(MARKER.search(t) for t in out.values())
        # 2. well-formed exact unique edits apply exactly, with no problems
        if all_exact:
            assert out[path] == reference(text, edits) and problems == []
        # 3. anything malformed or unmatched is reported, never silently dropped
        if "=======\n=======" in reply or "not in the file" in reply:
            assert problems
