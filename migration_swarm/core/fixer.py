"""Residue fixer (core, optional pack hook `fixer`): after the swarm, one tool-using agent on the strong model
finishes the units the swarm could not. Cheap parallel workers do the bulk; the agent iterates on the hard tail
with the pack's own checks, the way a single coding agent would.

The agent loop runs on the host, so API keys never enter a container. The pack supplies narrow tools (read
files, edit only the residue files, run the pack's checks in its sandbox) and a `collect()` that returns the
drafts as candidates. Those are judged exactly like any worker's candidate, tests included.

Pack hook: fixer(ctx, setup, unit_files, residue_units, units) -> (system, task, tools, collect)
"""

from __future__ import annotations

from langchain.agents import create_agent
from langchain_core.messages import AIMessage
from langgraph.errors import GraphRecursionError

from migration_swarm.core import providers
from migration_swarm.core.budget import Usage


async def run(ctx, pack, setup: dict, unit_files: dict, residue: list[str], units: dict, accepted: list[str],
              *, chat=None) -> dict[str, dict]:
    """Returns {uid: verdict json} for the residue units the agent produced candidates for."""
    cfg = ctx.cfg
    fx = cfg.get("fixer") or {}
    left = ctx.meter.budget_usd - ctx.meter.spent_usd - ctx.meter.reserved_usd
    cap = min(float(fx.get("max_usd", 1.5)), left - 0.25)  # margin: one step can overshoot the cap
    if cap < 0.1:
        ctx.log(f"fixer: skipped, ${left:.2f} of budget left")
        return {}
    model = ctx.llm.model_for("escalation")
    if chat is None:
        if getattr(ctx.llm, "backend", "api") != "api":
            ctx.log("fixer: skipped (needs the api backend)")
            return {}
        chat = providers.chat_model(model, cfg["effort"].get("escalation", "medium"), int(cfg["max_output_tokens"]),
                                    int(cfg["api_max_retries"]))
    system, task, tools, collect = pack.fixer(ctx, setup, unit_files, residue, units)
    middleware = []
    if providers.supports_cache_control(model):  # the conversation grows every turn; cache it
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
        middleware.append(AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore"))
    agent = create_agent(chat, tools, system_prompt=system, middleware=middleware)
    files = [f for uid in residue for f in unit_files[uid]]
    ctx.emit("agent_start", agent="__fixer__", role="escalation", unit="residue", files=files, model=model,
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
                        calls = ", ".join(c["name"] for c in m.tool_calls) or "done"
                        ctx.emit("agent_progress", agent="__fixer__", chars=steps, tail=f"step {steps}: {calls}")
            if ctx.meter.spent_usd - start > cap:
                why = "budget cap"
                break
    except GraphRecursionError:
        why = "step cap"
    spent = ctx.meter.spent_usd - start
    ctx.log(f"fixer: stopped ({why}) after {steps} model calls, ${spent:.2f}")
    ctx.emit("agent_done", agent="__fixer__", unit="residue", cost_usd=round(spent, 4), error=None if why == "done" else why)
    candidates = collect()
    if not candidates:
        return {}
    ctx.emit("judge_start", layer=99, units=list(candidates))
    return pack.judge(ctx, setup, unit_files, candidates, accepted, 99)
