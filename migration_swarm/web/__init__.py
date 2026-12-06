"""Local web dashboard for migration runs: `migration-swarm web`.

Standard library only. Binds 127.0.0.1 and is read-only: it serves the page, plus a JSON view of the run folders
it discovers (the runs directory and eval runs). Clients name runs by an opaque key from /api/runs, never by a
path. The page polls /api/run once a second, which works for runs in any process (CLI, eval, MCP).
"""

from __future__ import annotations

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from migration_swarm.core import runs
from migration_swarm.core.events import live_name

PAGE = Path(__file__).parent / "index.html"
ROOT = Path(__file__).resolve().parents[2]


def _json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def discover(extra: list[Path] | None = None) -> dict[str, Path]:
    """key -> run dir, for every run folder we may serve (has run.json)."""
    dirs: list[Path] = list(extra or [])
    if runs.RUNS_DIR.is_dir():
        dirs += [p for p in runs.RUNS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")]
    if (ROOT / "evals").is_dir():
        dirs += list((ROOT / "evals").glob("*/*/work/runs/*/*/*/swarm"))
    out = {}
    for d in dirs:
        d = d.resolve()
        if (d / "run.json").exists():
            out[_key(d)] = d
    return out


def _key(d: Path) -> str:
    try:
        return d.relative_to(ROOT).as_posix().replace("/", "~")
    except ValueError:
        return d.name


def run_summary(key: str, d: Path) -> dict:
    meta, st, rep = _json(d / "run.json", {}), _json(d / "status.json", {}), _json(d / "report.json")
    cost = st.get("cost") or {}
    return {"key": key, "run_id": meta.get("run_id", d.name), "migration": meta.get("migration"),
            "repo": Path(meta.get("source_repo") or d.name).name, "label": _label(d),
            "phase": st.get("phase"), "stop_reason": st.get("stop_reason"),
            "complete": _all_converted(rep),
            "spent_usd": cost.get("spent_usd"), "budget_usd": cost.get("budget_usd"),
            "updated_at": st.get("updated_at"), "mtime": (d / "status.json").stat().st_mtime if (d / "status.json").exists() else 0}


def _all_converted(rep: dict | None) -> bool | None:
    """True when a finished run converted every unit (report "complete" only means it was not stopped early)."""
    if not rep:
        return None
    by = (rep.get("result") or {}).get("files_by_status") or {}
    return bool(rep.get("complete")) and not any(by.get(k) for k in ("failed", "pending", "not_reached", "stopped_mid_retry"))


def _label(d: Path) -> str:
    parts = d.parts
    if "evals" in parts:  # evals/<migration>/<dir>/work/runs/<repo>/<system>/<n>/swarm
        i = parts.index("evals")
        return f"eval {parts[i + 2]}"
    return "run"


def _compact_units(units: dict) -> dict:
    out = {}
    for uid, u in units.items():
        hist = u.get("history") or []
        last = next((h for h in reversed(hist) if h.get("reasons")), None)
        out[uid] = {"status": u.get("status"), "attempts": u.get("attempts", 0), "model": u.get("model"),
                    "reopened": sum(1 for h in hist if h.get("model") == "collateral"),
                    "last_reason": (last["reasons"][0][:300] if last else None),
                    "model_call_s": u.get("model_call_s")}
    return out


def run_state(d: Path, after: int) -> dict:
    """Everything the page shows, plus events appended since byte offset `after`."""
    events, offset = [], after
    ev_path = d / "events.jsonl"
    if ev_path.exists():
        with ev_path.open("rb") as f:
            f.seek(after)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                try:
                    events.append(json.loads(raw))
                except ValueError:
                    pass
    units = _json(d / "units.json", {})
    units = units.get("units", units) if isinstance(units, dict) else {}
    brief = _json(d / "brief.json")
    report = _json(d / "report.json")
    return {"run": _json(d / "run.json", {}), "status": _json(d / "status.json", {}),
            "plan": _json(d / "plan.json", {}), "units": _compact_units(units),
            "brief": {"global": brief.get("global"), "hard": [u for u, v in (brief.get("units") or {}).items() if v.get("hard")]}
            if brief else None,
            "progress": _json(d / "progress.json", {}), "events": events, "offset": offset,
            "report": {"complete": _all_converted(report), "stop_reason": report.get("stop_reason"),
                       "branch": report.get("branch"), "final": report.get("final")} if report else None}


def unit_detail(d: Path, uid: str) -> dict | None:
    units = _json(d / "units.json", {})
    units = units.get("units", units) if isinstance(units, dict) else {}
    u = units.get(uid)
    if u is None:
        return None
    return {"uid": uid, "status": u.get("status"), "escapes": u.get("escapes"),
            "history": [{"attempt": h.get("attempt"), "model": h.get("model"), "degraded": h.get("degraded"),
                         "reasons": [r[:1500] for r in (h.get("reasons") or [])[:12]]} for h in u.get("history") or []]}


def agent_live(d: Path, agent: str, after: int) -> dict:
    """An agent's live transcript: a worker's reply and thinking so far, and a tool agent's steps since byte `after`."""
    name = live_name(agent)  # sanitized: stays inside the run's live/ folder
    live = d / "live"
    txt = live / f"{name}.txt"
    entries, offset = [], after
    log = live / f"{name}.jsonl"
    if log.exists():
        with log.open("rb") as f:
            f.seek(after)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                try:
                    entries.append(json.loads(raw))
                except ValueError:
                    pass
    text = txt.read_text(errors="replace") if txt.exists() else None
    th = live / f"{name}.thinking.txt"
    thinking = th.read_text(errors="replace")[-30000:] if th.exists() else None
    return {"agent": agent, "text": text[-60000:] if text else text, "thinking": thinking, "entries": entries,
            "offset": offset}


class Handler(BaseHTTPRequestHandler):
    extra: list[Path] = []

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, default=str).encode(), "application/json")

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/", "/index.html"):
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        found = discover(self.extra)
        if url.path == "/api/runs":
            items = sorted((run_summary(k, d) for k, d in found.items()), key=lambda r: -r["mtime"])
            return self._json(items)
        d = found.get(q.get("key", ""))
        if d is None:
            return self._json({"error": "unknown run"}, 404)
        if url.path == "/api/run":
            return self._json(run_state(d, int(q.get("after", 0) or 0)))
        if url.path == "/api/agent":
            return self._json(agent_live(d, q.get("agent", ""), int(q.get("after", 0) or 0)))
        if url.path == "/api/unit":
            detail = unit_detail(d, q.get("uid", ""))
            return self._json(detail if detail else {"error": "unknown unit"}, 200 if detail else 404)
        return self._json({"error": "not found"}, 404)


def make_server(port: int = 8765, extra: list[Path] | None = None) -> ThreadingHTTPServer:
    handler = type("RunHandler", (Handler,), {"extra": list(extra or [])})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)  # localhost only


def serve(port: int = 8765, extra: list[Path] | None = None, open_browser: bool = True, select: str | None = None) -> None:
    for p in range(port, port + 20):  # the default port may be taken by something else: use the next free one
        try:
            srv = make_server(p, extra)
            break
        except OSError:
            continue
    else:
        srv = make_server(0, extra)  # any free port
    url = f"http://127.0.0.1:{srv.server_address[1]}/" + (f"#{select}" if select else "")
    print(f"migration-swarm dashboard: {url}  (ctrl-c to stop)", flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
