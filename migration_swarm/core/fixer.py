"""Tail agent (core, optional pack hook `fixer`): cheap parallel workers do the bulk; units they cannot finish go
to one tool-using agent on the strong model. It iterates with the pack's own checks, like a single coding agent,
and may edit already-accepted units when the fix belongs there. (With it, the ladder skips one-shot escalations.)

The agent loop runs on the host, so API keys never enter a container. The pack supplies narrow tools (read files,
edit migrated files in memory, run the pack's checks in its sandbox) and a `collect()`. Every unit the agent
changed is judged together, tests included; if a previously accepted unit regresses, all its changes are rolled
back and only the residue units are judged.

Pack hook: fixer(ctx, setup, unit_files, residue_units, units) -> (system, task, tools, collect), where
collect() -> ({uid: candidate} for every unit the agent changed, {path: text} for other changed files).
Returns verdicts for those units; residue units always included.
"""

from __future__ import annotations

import functools
import threading
import traceback

from langchain.agents import create_agent
from langchain_core.messages import AIMessage
from langgraph.errors import GraphRecursionError

from migration_swarm.core import providers, runs
from migration_swarm.core.budget import Usage


async def run(ctx, pack, setup: dict, unit_files: dict, residue: list[str], units: dict, accepted: list[str],
              *, chat=None, model_role: str = "escalation", guidance: str = "") -> dict[str, dict]:
    """Returns {uid: verdict json (+ "files": the candidate)} for every unit the agent changed."""
    cfg = ctx.cfg
    fx = cfg.get("fixer") or {}
    left = ctx.meter.budget_usd - ctx.meter.spent_usd - ctx.meter.reserved_usd
    caps = fx.get("max_usd", 1.5)
    cap = min(float(caps.get(model_role, 1.5) if isinstance(caps, dict) else caps), left - 0.25)  # one step can overshoot
    if cap < 0.1:
        ctx.log(f"fixer: skipped, ${left:.2f} of budget left")
        return {}
    model = ctx.llm.model_for(model_role)
    if chat is None:
        if getattr(ctx.llm, "backend", "api") != "api":
            ctx.log("fixer: skipped (needs the api backend)")
            return {}
        # most agent steps are mechanical (read, edit, check): thinking is most of the cost, so effort is low
        chat = providers.chat_model(model, fx.get("effort", "low"), int(cfg["max_output_tokens"]),
                                    int(cfg["api_max_retries"]))
    system, task, tools, collect = pack.fixer(ctx, setup, unit_files, residue, units)
    if guidance:
        task = guidance + "\n\n" + task
    tools = _serialized(tools)
    middleware = []
    if providers.supports_cache_control(model):  # the conversation grows every turn; cache it
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
        middleware.append(AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore"))
    agent = create_agent(chat, tools, system_prompt=system, middleware=middleware)
    files = [f for uid in residue for f in unit_files[uid]]
    ctx.emit("agent_start", agent="__fixer__", role=model_role, unit="residue", files=files, model=model,
             attempt=0, degraded=False)
    start, steps, why = ctx.meter.spent_usd, 0, "done"
    try:
        async for update in agent.astream({"messages": [{"role": "user", "content": task}]}, stream_mode="updates",
                                          config={"recursion_limit": 2 * int(fx.get("max_steps", 60)) + 1}):
            for val in update.values():
                for m in (val or {}).get("messages", []) if isinstance(val, dict) else []:
                    if isinstance(m, AIMessage) and m.usage_metadata:
                        steps += 1
                        ctx.meter.settle(0.0, model, Usage.from_langchain(m.usage_metadata), key="__fixer__")
                        runs.write_status(ctx)  # persist spend every step: a killed run still records it
                        calls = ", ".join(c["name"] for c in m.tool_calls) or "done"
                        ctx.emit("agent_progress", agent="__fixer__", chars=steps, tail=f"step {steps}: {calls}")
            if ctx.meter.spent_usd - start > cap:
                why = "budget cap"
                break
    except GraphRecursionError:
        why = "step cap"
    except Exception as e:  # drafts made so far are still judged below; the judge is the safety net
        why = f"error: {type(e).__name__}: {e}"[:200]
        (ctx.run_dir / "fixer_error.txt").write_text(traceback.format_exc())
    spent = ctx.meter.spent_usd - start
    ctx.log(f"fixer: {model_role} agent stopped ({why}) after {steps} model calls, ${spent:.2f}")
    ctx.emit("agent_done", agent="__fixer__", unit="residue", cost_usd=round(spent, 4), error=None if why == "done" else why)
    candidates, extra = collect()
    if not candidates:
        return {}
    # All of the agent's changes are judged together. If any previously accepted unit no longer passes, they are
    # all rolled back and only the residue units' drafts are judged: the agent can never make the result worse.
    pre = ctx.git("rev-parse", "HEAD")
    for path, text in extra.items():  # e.g. the shared types file
        (ctx.workdir / path).write_text(text)
    others = [u for u in accepted if u not in candidates]
    ctx.emit("judge_start", layer=99, units=list(candidates))
    verdicts = _with_files(pack.judge(ctx, setup, unit_files, candidates, others, 99), candidates)
    regressed = [u for u, v in verdicts.items() if u not in residue and not v["accepted"]]
    if not regressed:
        if extra:
            ctx.commit("migration-swarm: tail agent updates shared files", paths=tuple(extra))
        return verdicts
    ctx.log(f"fixer: its changes broke accepted units {regressed[:5]}; rolling back and judging the residue alone")
    ctx.git("reset", "-q", "--hard", pre)
    only = {u: c for u, c in candidates.items() if u in residue}
    return _with_files(pack.judge(ctx, setup, unit_files, only, accepted, 99), only) if only else {}


def _with_files(verdicts: dict, candidates: dict) -> dict:
    return {u: {**v, "files": candidates[u]["files"]} for u, v in verdicts.items()}


def _serialized(tools: list) -> list:
    """The agent may call several tools at once and LangChain runs them in parallel threads; pack tools share
    drafts and the working tree, so run them one at a time."""
    lock = threading.Lock()

    def wrap(fn):
        @functools.wraps(fn)
        def locked(*a, **k):
            with lock:
                return fn(*a, **k)
        return locked
    return [wrap(t) if callable(t) and not hasattr(t, "invoke") else t for t in tools]
