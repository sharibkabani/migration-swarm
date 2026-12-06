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


def test_live_transcripts_for_workers_and_tool_agents(tmp_path):
    bus = EventBus(tmp_path / "events.jsonl")
    bus.emit("agent_progress", agent="src/a.js", chars=5, tail="x", text="first")
    bus.emit("agent_progress", agent="src/a.js", chars=11, tail="x", text="first chunk",   # throttled: not yet written
             thinking="The cast is needed because")
    bus.emit("agent_done", agent="src/a.js")                                                 # ... but flushed at the end
    assert (tmp_path / "live" / "src__a.js.txt").read_text() == "first chunk"
    assert (tmp_path / "live" / "src__a.js.thinking.txt").read_text() == "The cast is needed because"
    bus.emit("agent_log", agent="__fixer__", entry={"type": "tool_call", "name": "edit_many", "args": {"path": "a.ts"}})
    bus.emit("agent_log", agent="__fixer__", entry={"type": "tool_result", "name": "edit_many", "text": "ok"})
    events = (tmp_path / "events.jsonl").read_text() if (tmp_path / "events.jsonl").exists() else ""
    assert "agent_log" not in events and "first chunk" not in events                     # kept out of events.jsonl

    d = tmp_path
    (d / "run.json").write_text(json.dumps({"run_id": "r"}))
    srv = web.make_server(port=0, extra=[d])
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        key = next(r["key"] for r in json.loads(_get(port, "/api/runs")[1]) if r["run_id"] == "r")
        worker = json.loads(_get(port, f"/api/agent?key={key}&agent=src/a.js")[1])
        assert worker["text"] == "first chunk" and worker["thinking"] == "The cast is needed because"
        tool = json.loads(_get(port, f"/api/agent?key={key}&agent=__fixer__&after=0")[1])
        assert [e["type"] for e in tool["entries"]] == ["tool_call", "tool_result"] and tool["entries"][0]["args"] == {"path": "a.ts"}
        again = json.loads(_get(port, f"/api/agent?key={key}&agent=__fixer__&after={tool['offset']}")[1])
        assert again["entries"] == []                                                        # incremental
        sneaky = json.loads(_get(port, f"/api/agent?key={key}&agent=../../../etc/passwd")[1])
        assert sneaky["text"] is None and sneaky["entries"] == []                            # stays inside live/
    finally:
        srv.shutdown()
        srv.server_close()


def test_thinking_text_reads_summarized_thinking_blocks():
    from langchain_core.messages import AIMessage
    from migration_swarm.core.llm import thinking_text
    msg = AIMessage(content=[{"type": "thinking", "thinking": "Check the regex ", "signature": "s"},
                             {"type": "thinking", "thinking": "groups first."}, {"type": "text", "text": "Done."}])
    assert thinking_text(msg) == "Check the regex groups first." and msg.text == "Done."
    assert thinking_text(AIMessage(content="plain")) == ""
