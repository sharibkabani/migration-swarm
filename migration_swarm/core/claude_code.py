"""Claude Code as a baseline system: `claude -p` in the locked-down agent container (core/agent_sandbox), with
the same model, budget and usage pricing as the swarm. A pack supplies the task text, the image and its
self-check bundle; scoring is the pack's, identical for every system.

Credentials (never the engine's key):
  llm_backend api   MSW_BASELINE_ANTHROPIC_API_KEY, a separate spend-limited key (`--bare` mode).
  llm_backend plan  CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`: runs on your Claude plan, not billed.
                    `--bare` is dropped because bare mode never reads OAuth credentials. A run stopped by
                    the plan's usage limit is resumed (same session) after the reset.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from migration_swarm.core import agent_sandbox
from migration_swarm.core.budget import Usage, price_usage
from migration_swarm.core.evals import SystemOutput
from migration_swarm.core.sandbox import Mount


def _repriced(model_usage: dict, prices: dict) -> float | None:
    """Price Claude Code's per-model token usage with the same table the swarm uses (apples to apples)."""
    total, ok = 0.0, False
    for model, u in (model_usage or {}).items():
        key = next((k for k in prices if model.startswith(k)), None)
        if key is None:
            return None
        usage = Usage(input_tokens=u.get("inputTokens", 0), output_tokens=u.get("outputTokens", 0),
                      cache_read=u.get("cacheReadInputTokens", 0), cache_write_5m=u.get("cacheCreationInputTokens", 0))
        total += price_usage(prices, key, usage)
        ok = True
    return round(total, 6) if ok else None


def _auth(cfg: dict) -> tuple[dict, list[str]]:
    if cfg.get("llm_backend") == "plan":
        tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
        if not tok:
            raise RuntimeError("llm_backend plan: set CLAUDE_CODE_OAUTH_TOKEN in .env (create it with `claude setup-token`)")
        return {"CLAUDE_CODE_OAUTH_TOKEN": tok}, []
    key = os.environ.get("MSW_BASELINE_ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("MSW_BASELINE_ANTHROPIC_API_KEY is not set (separate, spend-limited key for the Claude Code "
                           "baselines), or run with --backend plan")
    return {"ANTHROPIC_API_KEY": key}, ["--bare"]


LIMIT_WORDS = ("usage limit", "rate limit", "hit your limit", "limit reached")


def _parse_stream(output: str) -> tuple[dict | None, dict | None]:
    """Last result message and last rejected rate-limit info from `--output-format stream-json` output."""
    result = rejected = None
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        if m.get("type") == "result":
            result = m
        elif m.get("type") == "rate_limit_event" and (m.get("rate_limit_info") or {}).get("status") == "rejected":
            rejected = m["rate_limit_info"]
    return result, rejected


def _limited(result: dict, rejected: dict | None) -> bool:
    if not result.get("is_error"):
        return False
    text = (str(result.get("result") or "") + " ".join(result.get("errors") or [])).lower()
    return rejected is not None or result.get("api_error_status") == 429 or any(w in text for w in LIMIT_WORDS)


def _sum_usage(results: list[dict]) -> tuple[dict, dict]:
    usage: dict = {}
    model_usage: dict = {}
    for r in results:
        for k, v in (r.get("usage") or {}).items():
            if isinstance(v, (int, float)):
                usage[k] = usage.get(k, 0) + v
        for m, mu in (r.get("modelUsage") or {}).items():
            acc = model_usage.setdefault(m, {})
            for k, v in mu.items():
                if isinstance(v, (int, float)):
                    acc[k] = acc.get(k, 0) + v
    return usage, model_usage




def run(tree: Path, image: str, task: str, run_dir: Path, cfg: dict, *, bundle: Path,
        mounts: list[Mount] | None = None, flags: list[str] | None = None, env: dict | None = None) -> SystemOutput:
    """One Claude Code session on `tree` (mounted at /work) until it stops. `bundle` (mounted at /opt/msw-run)
    holds the pack's self-check; the prompt is written there too."""
    auth_env, auth_flags = _auth(cfg)
    model = cfg["models"]["escalation"].split(":", 1)[-1]
    flags = [*auth_flags, "--output-format", "stream-json", "--verbose", "--model", model,
             "--permission-mode", "bypassPermissions", *(flags or [])]
    # Claude Code's own state (sessions) lives in a per-run dir so a plan-limited run can be resumed.
    claude_home = run_dir / "claude-config"
    claude_home.mkdir(parents=True, exist_ok=True)
    mounts = [Mount(bundle, "/opt/msw-run"), Mount(claude_home, "/opt/msw-claude", read_only=False), *(mounts or [])]
    (bundle / "prompt.txt").write_text(task)
    (bundle / "continue.txt").write_text("You were paused by a usage limit. Continue the task where you left off.")
    plan_cfg = cfg.get("plan") or {}
    max_wait, poll = float(plan_cfg.get("max_wait_s", 6 * 3600)), float(plan_cfg.get("poll_s", 900))
    session_id = str(uuid.uuid4())
    results: list[dict] = []
    waited = 0.0
    log = []
    start = time.monotonic()
    while True:
        spent = sum(r.get("total_cost_usd") or 0 for r in results)
        remaining = max(cfg["budget_usd"] - spent, 0.01)
        head = (f"claude -p \"$(cat /opt/msw-run/prompt.txt)\" --session-id {session_id}" if not results else
                f"claude -p \"$(cat /opt/msw-run/continue.txt)\" --resume {session_id}")
        cmd = f"cd /work && {head} {' '.join(flags)} --max-budget-usd {remaining:.2f}"
        res = agent_sandbox.run_agent(tree, image, cmd, auth_env=auth_env,
                                      timeout_s=int(cfg.get("baseline_timeout_s", 7200)), mounts=mounts,
                                      env={"CLAUDE_CONFIG_DIR": "/opt/msw-claude", **(env or {})})
        log.append(res.output)
        result, rejected = _parse_stream(res.output)
        if result is None:
            break
        results.append(result)
        if cfg.get("llm_backend") != "plan" or not _limited(result, rejected):
            break
        resets = (rejected or {}).get("resetsAt")
        wait = max((resets + 30 - time.time()) if resets else poll, 60)
        if waited + wait > max_wait:
            break
        time.sleep(wait)
        waited += wait
    wall = time.monotonic() - start - waited
    (run_dir / "claude.log").write_text("\n\n===== resumed =====\n\n".join(log))
    if not results:
        return SystemOutput(tree, wall, None, None, {"exit_code": res.exit_code}, error=f"no result JSON (exit {res.exit_code})")
    last = results[-1]
    usage, model_usage = _sum_usage(results)
    extra = {"num_turns": sum(r.get("num_turns") or 0 for r in results), "terminal_reason": last.get("terminal_reason"),
             "is_error": last.get("is_error"), "claude_reported_cost_usd": round(sum(r.get("total_cost_usd") or 0 for r in results), 6),
             "repriced_cost_usd": _repriced(model_usage, cfg["prices"]),
             "subagents_spawned": sum((r.get("subagent_stats") or {}).get("spawned") or 0 for r in results),
             "subagents_completed": sum((r.get("subagent_stats") or {}).get("completed") or 0 for r in results),
             "plan_limit_wait_s": round(waited, 1), "sessions": len(results)}
    (run_dir / "claude_result.json").write_text(json.dumps(results, indent=1))
    error = None
    if last.get("is_error"):
        error = ("plan usage limit (gave up waiting)" if _limited(last, None) else
                 f"claude error: {last.get('terminal_reason') or last.get('subtype')}")
    return SystemOutput(tree, wall, extra["claude_reported_cost_usd"],
                        {"input": usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                         + usage.get("cache_creation_input_tokens", 0), "output": usage.get("output_tokens", 0)},
                        extra, error=error)
