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
import time
import json
import threading
import traceback

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.errors import GraphRecursionError

from migration_swarm.core import plan_llm, providers, runs
from migration_swarm.core.budget import Usage
from migration_swarm.core.llm import thinking_text


def agent_cap(ctx, model_role: str, max_usd: float | None) -> float:
    """Spend cap for one agent pass: its configured cap, never past the run's budget (one step can overshoot)."""
    fx = ctx.cfg.get("fixer") or {}
    caps = fx.get("max_usd", 1.5)
    if max_usd is None:
        max_usd = float(caps.get(model_role, 1.5) if isinstance(caps, dict) else caps)
    left = ctx.meter.budget_usd - ctx.meter.spent_usd - ctx.meter.reserved_usd
    return min(max_usd, left - 0.25)


async def run_agent(ctx, *, name: str, system: str, task: str, tools: list, cap: float, model_role: str = "escalation",
                    files: list[str] | None = None, chat=None) -> int:
    """One tool-using agent pass, shared by every agent role (tail agent, lead, polish, config). The loop runs on
    the host: LangChain create_agent for API backends, the Agent SDK on a Claude plan (pausing through plan
    limits). Tools run one at a time. Spend is metered and capped; every step is logged to agent_steps.jsonl.
    Returns the number of model steps made (0 if the agent never ran)."""
    fx = ctx.cfg.get("fixer") or {}
    model = ctx.llm.model_for(model_role)
    on_plan = chat is None and getattr(ctx.llm, "backend", "api") == "plan"
    if chat is None and not on_plan:
        # most agent steps are mechanical (read, edit, check): thinking is most of the cost, so effort is low
        chat = providers.chat_model(model, fx.get("effort", "low"), int(ctx.cfg["max_output_tokens"]),
                                    int(ctx.cfg["api_max_retries"]))
    tools = _serialized(tools)
    agent_id = f"__{name}__"
    ctx.emit("agent_start", agent=agent_id, role=model_role, unit=name, files=files or [], model=model,
             attempt=0, degraded=False)
    start, steps, why = ctx.meter.spent_usd, 0, "done"
    step_log = ctx.run_dir / "agent_steps.jsonl"
    made = {"n": 0}

    def note(entry: dict) -> None:  # the live transcript: text, tool calls with arguments, tool results
        ctx.emit("agent_log", agent=agent_id, entry=_clip(entry))

    def record(n: int, calls: str, usage: Usage | None = None) -> None:  # durable per-step log: time, money, tokens
        made["n"] += 1
        row = {"t": round(time.time(), 3), "agent": name, "role": model_role, "step": n,
               "calls": calls, "spent_usd": round(ctx.meter.spent_usd - start, 5)}
        if usage:  # which kind of token the step paid for: new context (cache write), re-read context, output
            row.update(out=usage.output_tokens, write=usage.cache_write_5m + usage.cache_write_1h,
                       read=usage.cache_read, uncached=usage.input_tokens)
        with step_log.open("a") as f:
            f.write(json.dumps(row) + "\n")
        ctx.emit("agent_progress", agent=agent_id, chars=n, tail=f"step {n}: {calls}")

    if on_plan:
        while True:  # a plan usage limit pauses the agent like any plan call; the work so far is kept
            await ctx.llm.wait_for_plan()
            try:
                n, usage, status = await plan_llm.plan_agent(
                    model, fx.get("effort", "low"), system, task, tools, max_turns=int(fx.get("max_steps", 60)),
                    max_usd=max(cap - (ctx.meter.spent_usd - start), 0.05), on_step=lambda i, c: record(steps + i, c),
                    on_event=note)
                steps += n
                ctx.meter.settle(0.0, model, usage, key=agent_id)
                runs.write_status(ctx)
                why = "done" if status == "success" else status
                break
            except plan_llm.PlanRateLimited as e:
                ctx.llm.note_plan_limit(e)  # raises PlanLimitReached past plan.max_wait_s: a resumable stop
            except Exception as e:  # the work so far is still judged by the caller
                why = f"error: {type(e).__name__}: {e}"[:200]
                (ctx.run_dir / f"{name}_error.txt").write_text(traceback.format_exc())
                break
    else:
        why = await _langchain_loop(ctx, chat, model, system, task, tools, fx, cap, start, record, note)
        steps = made["n"]
    spent = ctx.meter.spent_usd - start
    ctx.log(f"{name}: {model_role} agent stopped ({why}) after {steps} model calls, ${spent:.2f}")
    ctx.emit("agent_done", agent=agent_id, unit=name, cost_usd=round(spent, 4), error=None if why == "done" else why)
    return made["n"]


async def run(ctx, pack, setup: dict, unit_files: dict, residue: list[str], units: dict, accepted: list[str],
              *, chat=None, model_role: str = "escalation", guidance: str = "", keep: frozenset = frozenset(),
              max_usd: float | None = None) -> dict[str, dict]:
    """The tail agent: finishes `residue` units with the pack's tools, then judges what it changed.
    Returns {uid: verdict json (+ "files": the candidate)} for every unit the agent changed."""
    cap = agent_cap(ctx, model_role, max_usd)
    if cap < 0.1:
        ctx.log(f"fixer: skipped, ${cap + 0.25:.2f} of budget left")
        return {}
    system, task, tools, collect = pack.fixer(ctx, setup, unit_files, residue, units)
    if guidance:
        task = guidance + "\n\n" + task
    made = await run_agent(ctx, name="fixer", system=system, task=task, tools=tools, cap=cap, model_role=model_role,
                           files=[f for uid in residue for f in unit_files[uid]], chat=chat)
    if not made:  # the agent never ran (e.g. no budget left): its inputs were judged already
        return {}
    return _judge(ctx, pack, setup, unit_files, residue, accepted, collect, keep)


async def _langchain_loop(ctx, chat, model, system, task, tools, fx, cap, start, record, note=lambda e: None) -> str:
    """The agent loop for API backends (any LangChain provider)."""
    middleware = []
    if providers.supports_cache_control(model):  # the conversation grows every turn; cache it
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
        middleware.append(AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore"))
    agent = create_agent(chat, tools, system_prompt=system, middleware=middleware)
    why, steps = "done", 0
    try:
        async for update in agent.astream({"messages": [{"role": "user", "content": task}]}, stream_mode="updates",
                                          config={"recursion_limit": 2 * int(fx.get("max_steps", 60)) + 1}):
            for val in update.values():
                for m in (val or {}).get("messages", []) if isinstance(val, dict) else []:
                    if isinstance(m, AIMessage):
                        if (thought := thinking_text(m)).strip():
                            note({"type": "thinking", "text": thought})
                        if m.text.strip():
                            note({"type": "text", "text": m.text})
                        for call in m.tool_calls:
                            note({"type": "tool_call", "name": call["name"], "args": call["args"]})
                    elif isinstance(m, ToolMessage):
                        note({"type": "tool_result", "name": m.name, "text": m.text})
                    if isinstance(m, AIMessage) and m.usage_metadata:
                        steps += 1
                        usage = Usage.from_langchain(m.usage_metadata)
                        ctx.meter.settle(0.0, model, usage, key="__fixer__")
                        runs.write_status(ctx)  # persist spend every step: a killed run still records it
                        record(steps, ", ".join(c["name"] for c in m.tool_calls) or "done", usage)
            if ctx.meter.spent_usd - start > cap:
                why = "budget cap"
                break
    except GraphRecursionError:
        why = "step cap"
    except Exception as e:  # drafts made so far are still judged below; the judge is the safety net
        why = f"error: {type(e).__name__}: {e}"[:200]
        (ctx.run_dir / "fixer_error.txt").write_text(traceback.format_exc())
    return why


def _judge(ctx, pack, setup, unit_files, residue, accepted, collect, keep=frozenset()) -> dict:
    """Judge the agent's changes so that the result is never worse than before it, keeping as much as possible.
    keep: residue units that are already accepted (a polish pass): failing them counts as a regression.
    Rounds, like a merge queue splitting a failing batch: (1) everything the agent changed; (2) without its
    changes to the accepted units that regressed; (3) the residue units alone. Each later round starts from a
    clean reset, so a failed round leaves nothing behind."""
    candidates, extra = collect()
    if not candidates:
        return {}
    pre = ctx.git("rev-parse", "HEAD")

    def regressions(verdicts: dict) -> list[str]:
        return [u for u, v in verdicts.items() if (u not in residue or u in keep) and not v["accepted"]]

    def attempt(cands: dict, with_extra: bool) -> tuple[dict, list[str]]:
        if with_extra:
            for path, text in extra.items():  # e.g. the shared types file
                (ctx.workdir / path).write_text(text)
        ctx.emit("judge_start", layer=99, units=list(cands))
        v = _with_files(pack.judge(ctx, setup, unit_files, cands, [u for u in accepted if u not in cands], 99), cands)
        bad = regressions(v)
        if not bad and with_extra and extra:
            ctx.commit("migration-swarm: tail agent updates shared files", paths=tuple(extra))
        return v, bad

    verdicts, bad = attempt(candidates, True)
    if not bad:
        return verdicts
    ctx.git("reset", "-q", "--hard", pre)
    partial = {u: c for u, c in candidates.items() if u not in bad}
    if any(u in residue and u not in keep for u in partial) and len(partial) < len(candidates):
        ctx.log(f"fixer: its changes broke accepted units {bad[:5]}; judging the rest of its changes without them")
        verdicts, bad2 = attempt(partial, True)
        if not bad2:
            return verdicts
        ctx.git("reset", "-q", "--hard", pre)
    ctx.log(f"fixer: rolling back its changes to accepted units {bad[:5]}; judging the residue alone")
    only = {u: c for u, c in candidates.items() if u in residue and u not in keep}
    return _with_files(pack.judge(ctx, setup, unit_files, only, accepted, 99), only) if only else {}


def _clip(entry: dict, limit: int = 4000) -> dict:
    """Keep transcript entries readable and bounded: long strings (file contents, test output) are cut."""
    def cut(v):
        if isinstance(v, str):
            return v if len(v) <= limit else v[:limit] + f"\n… ({len(v) - limit} more characters)"
        if isinstance(v, list):
            return [cut(x) for x in v[:50]]
        if isinstance(v, dict):
            return {k: cut(x) for k, x in v.items()}
        return v
    return cut(entry)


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
