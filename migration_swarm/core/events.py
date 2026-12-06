"""Run events: what the agents are doing, for live views and `events.jsonl`.

Emitters call ctx.emit(kind, **data). Listeners (e.g. the interactive dashboard) get every event in
the emitting thread, so they must be quick and thread-safe. Kinds used by the core:

  phase        {phase, detail}                                analyze / plan / setup / migrate / finalize / done
  layer        {index, count, units}
  agent_start  {agent, role, unit, files, model, attempt, degraded}
  agent_progress {agent, chars, tail}                          streaming output so far
  agent_done   {agent, unit, cost_usd, tokens, stop_reason, error}
  judge_start  {layer, units}
  judge_tests  {units, ok}                                    one (bisection) test run
  verdict      {unit, files, status, attempt, reasons}        accepted / degraded / rejected / failed
  steward      {requests, rejected}
  plan_wait    {until, reason}                                paused on a plan usage limit
  log          {msg}
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Callable

Listener = Callable[[dict], None]
EPHEMERAL = {"agent_progress", "agent_log"}  # high-frequency; delivered to listeners, not written to events.jsonl


def live_name(agent: str) -> str:
    """File name (no extension) of an agent's live transcript under live/: agent ids are unit paths or __name__."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", agent.replace("/", "__")).strip(".") or "agent"


class EventBus:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.listeners: list[Listener] = []
        self._lock = threading.Lock()
        # latest streaming line per running agent, for views in other processes (progress.json, <=2 writes/s)
        self._progress: dict[str, dict] = {}
        self._progress_written = 0.0
        self._text_written: dict[str, float] = {}
        self._latest_text: dict[str, tuple[str, str]] = {}  # (reply, thinking) so far

    def subscribe(self, fn: Listener) -> None:
        self.listeners.append(fn)

    def emit(self, kind: str, **data) -> None:
        ev = {"t": round(time.time(), 3), "kind": kind, **data}
        with self._lock:
            if self.path is not None and kind not in EPHEMERAL:
                with self.path.open("a") as f:
                    f.write(json.dumps(ev, default=str) + "\n")
            if self.path is not None and kind in ("agent_progress", "agent_done"):
                self._track_progress(kind, ev)
            if self.path is not None and kind == "agent_log":  # a tool agent's steps: text, tool calls, results
                live = self.path.with_name("live")
                live.mkdir(exist_ok=True)
                entry = {"t": ev["t"], **ev.get("entry", {})}
                with (live / f"{live_name(ev['agent'])}.jsonl").open("a") as f:
                    f.write(json.dumps(entry, default=str) + "\n")
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:  # a broken view must never break a run
                pass

    def _track_progress(self, kind: str, ev: dict) -> None:
        agent = ev.get("agent")
        if kind == "agent_done":
            self._progress.pop(agent, None)
            if self._latest_text.get(agent) is not None:  # the final reply, even if the last throttled write was skipped
                self._write_text(agent, *self._latest_text.pop(agent))
        else:
            if ev.get("text") is not None:
                self._latest_text[agent] = (ev["text"], ev.get("thinking") or "")
            self._progress[agent] = {"t": ev["t"], "chars": ev.get("chars"), "tail": ev.get("tail")}
            if ev.get("text") is not None and ev["t"] - self._text_written.get(agent, 0) >= 0.5:
                self._text_written[agent] = ev["t"]  # a worker's reply so far (live/<agent>.txt, .thinking.txt)
                self._write_text(agent, ev["text"], ev.get("thinking") or "")
        if kind == "agent_done" or ev["t"] - self._progress_written >= 0.5:
            self._progress_written = ev["t"]
            out = self.path.with_name("progress.json")
            tmp = out.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._progress))
            tmp.replace(out)  # atomic: readers never see a half-written file

    def _write_text(self, agent: str, text: str, thinking: str = "") -> None:
        live = self.path.with_name("live")
        live.mkdir(exist_ok=True)
        for suffix, body in ((".txt", text), (".thinking.txt", thinking)):
            if body or suffix == ".txt":
                tmp = live / f"{live_name(agent)}{suffix}.tmp"
                tmp.write_text(body)
                tmp.replace(live / f"{live_name(agent)}{suffix}")
