"""Local web dashboard: localhost-only, read-only JSON over discovered run folders; live agent progress file."""

import json
import threading
import time
import urllib.error
import urllib.request

from migration_swarm import web
from migration_swarm.core.events import EventBus


def _run_dir(tmp_path):
    d = tmp_path / "runs" / "r1"
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"run_id": "r1", "migration": "js-to-ts", "source_repo": "/x/yup"}))
    (d / "status.json").write_text(json.dumps({"phase": "migrate", "cost": {"spent_usd": 0.4, "budget_usd": 2.5}}))
    (d / "units.json").write_text(json.dumps({
        "src/a.js": {"status": "accepted", "attempts": 1, "history": [{"attempt": 0, "model": "m", "reasons": [],
                                                                       "output_files": {"src/a.ts": "SECRET DRAFT"}}]},
        "src/b.js": {"status": "failed", "attempts": 3, "history": [
            {"attempt": 0, "model": "m", "reasons": ["TS2339: nope"], "output_files": {"src/b.ts": "SECRET DRAFT"}},
            {"attempt": 1, "model": "collateral", "reasons": ["broken by a"]}]}}))
    (d / "events.jsonl").write_text(json.dumps({"t": 1.0, "kind": "phase", "phase": "migrate"}) + "\n")
    return d


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
        return r.status, r.read()


def test_dashboard_api_serves_runs_incrementally_and_safely(tmp_path):
    d = _run_dir(tmp_path)
    srv = web.make_server(port=0, extra=[d])
    assert srv.server_address[0] == "127.0.0.1"                       # never reachable from the network
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        code, page = _get(port, "/")
        assert code == 200 and b"migration-swarm" in page
        listing = json.loads(_get(port, "/api/runs")[1])
        key = next(r["key"] for r in listing if r["run_id"] == "r1")
        state = json.loads(_get(port, f"/api/run?key={key}&after=0")[1])
        assert state["units"]["src/b.js"]["status"] == "failed" and state["units"]["src/b.js"]["reopened"] == 1
        assert b"SECRET DRAFT" not in _get(port, f"/api/run?key={key}")[1]          # drafts never leave the run
        assert [e["kind"] for e in state["events"]] == ["phase"]
        with (d / "events.jsonl").open("a") as f:                         # incremental: only what's new
            f.write(json.dumps({"t": 2.0, "kind": "verdict", "unit": "src/b.js", "status": "failed"}) + "\n")
        more = json.loads(_get(port, f"/api/run?key={key}&after={state['offset']}")[1])
        assert [e["kind"] for e in more["events"]] == ["verdict"]
        unit = json.loads(_get(port, f"/api/unit?key={key}&uid=src/b.js")[1])
        assert unit["history"][0]["reasons"] == ["TS2339: nope"] and "output_files" not in unit["history"][0]
        for bad in ("/api/run?key=..~..~etc", "/api/run?key=/etc/passwd", "/api/unit?key=nope&uid=x"):
            try:
                _get(port, bad)
                raise AssertionError(f"{bad} should be refused")
            except urllib.error.HTTPError as e:
                assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_event_bus_keeps_live_agent_progress_for_other_processes(tmp_path):
    bus = EventBus(tmp_path / "events.jsonl")
    bus.emit("agent_progress", agent="src/a.js", chars=10, tail="export function a(")
    prog = json.loads((tmp_path / "progress.json").read_text())
    assert prog["src/a.js"]["tail"] == "export function a("
    assert "agent_progress" not in (tmp_path / "events.jsonl").read_text() if (tmp_path / "events.jsonl").exists() else True
    time.sleep(0.01)
    bus.emit("agent_done", agent="src/a.js", unit="src/a.js")
    assert json.loads((tmp_path / "progress.json").read_text()) == {}   # finished agents disappear
