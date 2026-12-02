"""Replays 329 real worker replies (Haiku and Sonnet, from paid and plan runs on cheerio and yup) through the
parser. These are the inputs that broke things in live runs (e.g. an edit block with two ======= lines pasted
markers into a file); the mocked tests never produced them. Rebuild: tests/fixtures/replies/build_corpus.py."""

import gzip
import json
from pathlib import Path

import pytest

from migration_swarm.migrations.js_to_ts.prompts import MARKER, parse_worker_output, ts_name
from tests.fixtures.replies.build_corpus import outcome

CASES = json.loads(gzip.decompress((Path(__file__).parent / "fixtures/replies/corpus.json.gz").read_bytes()))


def test_corpus_covers_every_outcome_kind():
    kinds = {k for c in CASES for k in c["expect"]["outcomes"].values()}
    assert {"full_file", "applied_edit", "rejected_edit", "no_usable_output"} <= kinds
    assert len(CASES) >= 300


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['run']}:{c['unit']}:{c['attempt']}")
def test_real_reply_parses_safely_and_as_recorded(case):
    out, _, problems = parse_worker_output(case["reply"], case["files"], case["previous"])
    expected = {ts_name(f) for f in case["files"]}
    assert set(out) <= expected                                      # never a file the unit does not own
    assert not any(MARKER.search(t) for t in out.values())           # never edit or merge markers in a draft
    assert all(t.endswith("\n") for t in out.values())
    assert outcome(case["reply"], case["files"], case["previous"]) == case["expect"]   # regression snapshot
