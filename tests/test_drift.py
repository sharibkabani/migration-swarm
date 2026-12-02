"""Runtime-drift check: canonical token streams of compiled JS (judge.mjs) + token diff (judge.py)."""

from pathlib import Path

import pytest

from migration_swarm.migrations.js_to_ts import tools
from migration_swarm.migrations.js_to_ts.judge import drift

FIXTURE = Path(__file__).parent / "fixtures" / "drift"
CASES = ["options.js", "parser.js", "fns.js", "jsdoc.js", "parens.js", "gutted.js", "precedence.js"]


def _tokens(tmp_path, side):
    tools.run_judge_script(FIXTURE, tmp_path, {
        "project": "/work/tsconfig.json", "outDir": f"/work/{side}", "buildInfo": f"/scratch/{side}.tsbuildinfo",
        "emit": False, "normalize": CASES, "normDir": f"/scratch/{side}_norm"})
    return {c: (tmp_path / f"{side}_norm" / c).read_text() for c in CASES}


@pytest.mark.docker
def test_equivalent_commonjs_export_forms_have_no_drift_but_gutting_is_caught(tmp_path):
    orig, cand = _tokens(tmp_path, "orig"), _tokens(tmp_path, "cand")
    for case in ("options.js", "parser.js", "fns.js", "jsdoc.js", "parens.js"):
        removed, added, rex, aex = drift(orig[case], cand[case])
        assert (removed, added) == (0, 0), (case, rex, aex)
    removed, added, rex, _ = drift(orig["gutted.js"], cand["gutted.js"])
    assert removed >= 3 and "a + 1" in rex[0]
    assert drift(orig["precedence.js"], cand["precedence.js"])[0] > 0   # dropping needed parens is a change


def test_drift_counts_tokens():
    assert drift("a\n=\n1\n", "a\n=\n1\n")[:2] == (0, 0)
    removed, added, rex, aex = drift("return\na\n+\n1\n", "return\n0\n")
    assert (removed, added) == (3, 1) and "[a + 1]" in rex[0] and "[0]" in aex[0]


def test_added_export_statements_are_found_whatever_the_token_budget():
    from migration_swarm.migrations.js_to_ts.judge import added_exports
    orig = "function\nparse\n(\n)\n{\n}\n"
    assert added_exports(orig, orig) == []
    assert added_exports(orig, orig + "module\n.\nexports\n=\nparse\n")      # seen on cheerio
    assert added_exports(orig, orig + "if\n(\nx\n)\nthrow\ne\n") == []        # a small guard is fine


def test_real_emitted_pairs_export_rule_and_drift_are_stable():
    """Real canonical emitted JS from runs: cheerio's parse/cheerio candidates that added `module.exports = ...`
    (one crashed every test), and every file accepted in a yup run (must not be flagged)."""
    import gzip
    import json
    from pathlib import Path

    from migration_swarm.migrations.js_to_ts.judge import added_exports, drift
    pairs = json.loads(gzip.decompress((Path(__file__).parent / "fixtures/emitted/pairs.json.gz").read_bytes()))
    assert sum(p["adds_export"] for p in pairs) == 2 and len(pairs) > 10
    for p in pairs:
        assert bool(added_exports(p["orig"], p["cand"])) == p["adds_export"], p["name"]
        assert list(drift(p["orig"], p["cand"])[:2]) == p["drift"], p["name"]
