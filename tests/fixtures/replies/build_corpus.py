"""Rebuild tests/fixtures/replies/corpus.json.gz from the raw replies saved by eval runs (evals/**/replies).

Each case is one real worker reply plus the draft the engine gave it (reconstructed with graph.retry_context),
and the parse outcome at build time. tests/test_reply_corpus.py replays every case: no crash, no markers, only
expected files, and the same outcome as recorded. After a deliberate parser change, rerun this script and review
the diff of outcomes. Usage: uv run python tests/fixtures/replies/build_corpus.py
"""
import gzip
import json
from pathlib import Path

from migration_swarm.core import graph
from migration_swarm.migrations.js_to_ts.prompts import parse_worker_output

ROOT = Path(__file__).resolve().parents[3]


def cases():
    for d in sorted((ROOT / "evals/js-to-ts").glob("*/work/runs/*/swarm/1/swarm")):
        if not (d / "replies").is_dir():
            continue
        units = json.loads((d / "units.json").read_text())
        units = units.get("units", units)
        drafts = json.loads((d / "setup.json").read_text()).get("initial_drafts", {})
        unit_files = json.loads((d / "plan.json").read_text())["unit_files"]
        for uid, u in units.items():
            files = unit_files[uid]
            seed = ({"inferred": True, "previous": {k: v for f in files for k, v in drafts[f]["files"].items()},
                     "reasons": [r for f in files for r in drafts[f]["reasons"]]} if all(f in drafts for f in files) else None)
            hist = [h for h in u["history"] if not str(h.get("model", "")).startswith(("agent", "collateral"))]
            for n, h in enumerate(hist):
                rp = d / "replies" / f"{uid.replace('/', '__')}.{h['attempt']}.txt"
                if not rp.exists():
                    continue
                raw = rp.read_text()
                text = raw.split("\n\n", 1)[1] if raw.startswith("stop_reason") else raw
                prev = (graph.retry_context(hist[:n], seed) or {}).get("previous")
                yield {"run": d.relative_to(ROOT / "evals/js-to-ts").parts[0], "unit": uid, "attempt": h["attempt"],
                       "files": files, "reply": text, "previous": prev, "expect": outcome(text, files, prev)}


def outcome(text, files, prev):
    outcomes = {}
    out, _, problems = parse_worker_output(text, files, prev, outcomes=outcomes)
    return {"files": sorted(out), "outcomes": outcomes, "problems": [p.split(":")[0][:50] for p in problems]}


if __name__ == "__main__":
    all_cases = list(cases())
    (Path(__file__).parent / "corpus.json.gz").write_bytes(gzip.compress(json.dumps(all_cases).encode(), 9))
    print(f"{len(all_cases)} cases")
