"""`llm_backend: plan` — model calls through the Claude Agent SDK, signed in with a Claude plan.

Each call is one Claude Code turn with no tools, no settings/CLAUDE.md, our own system prompt and no
session persistence, run in an empty directory. Usage draws from the plan's limits instead of being
billed (https://support.claude.com/en/articles/15036540). Auth: the host's Claude Code login or
CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`). ANTHROPIC_API_KEY is removed from the process
environment in this mode so nothing silently falls back to billed API calls.

Cost: the SDK reports token usage; the meter prices it with the same table as the API backend, so
$ figures stay comparable ("API-equivalent" cost). Nothing is charged.

Plan limits: when a call is rejected for a usage limit, the caller raises PlanRateLimited with the
window's reset time; LLM waits for it (all concurrent calls share one pause) up to
`plan.max_wait_s`, then stops the run as `plan_limit`, which `migration-swarm resume` continues.
"""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass

from migration_swarm.core.budget import BudgetExceeded, Usage


class PlanRateLimited(Exception):
    def __init__(self, resets_at: float | None, limit_type: str | None, detail: str = ""):
        super().__init__(f"plan usage limit ({limit_type or 'unknown window'}); resets at "
                         f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(resets_at)) if resets_at else 'unknown'} {detail}".strip())
        self.resets_at, self.limit_type = resets_at, limit_type


class PlanLimitReached(BudgetExceeded):
    """The plan's limit was hit and the reset is further away than plan.max_wait_s allows."""


@dataclass
class PlanReply:
    text: str
    usage: Usage
    stop_reason: str | None
    model_usage: dict | None = None


def usage_from_sdk(u: dict | None) -> Usage:
    """Claude Code's result usage: input_tokens excludes cache reads/writes (Messages API shape)."""
    u = u or {}
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens") or 0, cc.get("ephemeral_1h_input_tokens") or 0
    if not (w5 or w1):
        w5 = u.get("cache_creation_input_tokens") or 0
    return Usage(u.get("input_tokens") or 0, u.get("output_tokens") or 0, u.get("cache_read_input_tokens") or 0, w5, w1)


_CWD: str | None = None


def _cwd() -> str:
    global _CWD
    if _CWD is None:
        _CWD = tempfile.mkdtemp(prefix="msw-plan-")
    return _CWD


def disable_api_key() -> None:
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        os.environ.pop(k, None)


async def plan_call(model: str, effort: str, max_tokens: int, system: str, user: str, on_text=None) -> PlanReply:
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, RateLimitEvent, ResultError, ResultMessage,
                                  StreamEvent, TextBlock, query)

    from migration_swarm.core import providers

    opts = ClaudeAgentOptions(
        # thinking: adaptive explicitly, as the Messages API does by default for these models. Without it
        # Claude Code uses its own default mode, which on a 19 KB file measured ~65% more output tokens and
        # ~5x the prompt tokens of the same call with adaptive thinking.
        tools=[], system_prompt=system, model=model.split(":", 1)[-1], max_turns=1, effort="low" if effort == "none" else effort,
        thinking=providers.thinking(effort),
        setting_sources=[], cwd=_cwd(), extra_args={"no-session-persistence": None},
        include_partial_messages=on_text is not None,
        env={"CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens), "DISABLE_AUTOUPDATER": "1",
             "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    texts: list[str] = []
    rejected = None
    result = None
    streamed: list[str] = []
    thought: list[str] = []  # the summarized thinking, for the live views
    last = 0.0
    # On a failed run the SDK yields the error ResultMessage and then raises ResultError when the CLI
    # exits non-zero. The result message has everything we need, so handle that below instead.
    try:
        async for m in query(prompt=user, options=opts):
            if isinstance(m, StreamEvent):
                d = m.event.get("delta") or {}
                if m.event.get("type") == "content_block_delta" and d.get("type") in ("text_delta", "thinking_delta"):
                    (streamed if d["type"] == "text_delta" else thought).append(d.get("text") or d.get("thinking") or "")
                    if on_text and time.monotonic() - last > 0.4:
                        last = time.monotonic()
                        on_text("".join(streamed), "".join(thought))
            elif isinstance(m, AssistantMessage):
                texts += [b.text for b in m.content if isinstance(b, TextBlock)]
            elif isinstance(m, RateLimitEvent) and m.rate_limit_info.status == "rejected":
                rejected = m.rate_limit_info
            elif isinstance(m, ResultMessage):
                result = m
    except ResultError:
        if result is None:
            raise
    if result is None:
        raise RuntimeError("Claude Agent SDK returned no result")
    if result.is_error:
        msg = (result.result or "") + " ".join(result.errors or [])
        if "output token maximum" in msg:
            # The API returns a truncated reply with stop_reason max_tokens; Claude Code errors instead.
            # Report it the API way so the retry tells the model its reply was cut off.
            return PlanReply("".join(streamed) or "".join(texts), usage_from_sdk(result.usage), "max_tokens",
                             result.model_usage)
        if rejected is not None or result.api_error_status == 429 or any(
                w in msg.lower() for w in ("usage limit", "rate limit", "hit your limit", "limit reached")):
            ri = rejected
            raise PlanRateLimited(ri.resets_at if ri else None, ri.rate_limit_type if ri else None, msg[:200])
        raise RuntimeError(f"Claude Agent SDK error ({result.subtype}, status {result.api_error_status}): {msg[:500]}")
    return PlanReply("".join(texts) or (result.result or ""), usage_from_sdk(result.usage), result.stop_reason,
                     result.model_usage)


def tool_schema(fn) -> dict:
    """JSON schema of a pack tool's parameters for the Agent SDK. Annotations may be strings
    (from __future__ import annotations), e.g. "int | None" or "list[dict]"."""
    import inspect
    params = inspect.signature(fn).parameters

    def prop(ann) -> dict:
        a = ann if isinstance(ann, str) else getattr(ann, "__name__", str(ann))
        if "list" in a:
            return {"type": "array", "items": {"type": "object"}}
        return {"type": next((j for py, j in (("bool", "boolean"), ("int", "integer"), ("float", "number")) if py in a),
                             "string")}
    return {"type": "object", "properties": {n: prop(p.annotation) for n, p in params.items()},
            "required": [n for n, p in params.items() if p.default is inspect.Parameter.empty]}


async def plan_agent(model: str, effort: str, system: str, task: str, tools: list, *, max_turns: int,
                     max_usd: float, on_step=None, on_event=None) -> tuple[int, Usage, str]:
    """A tool-using agent on the Claude plan: the pack's Python tools become in-process MCP tools.
    Returns (assistant turns, usage, stop reason). Raises PlanRateLimited when the plan's limit stops it."""
    import asyncio
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, RateLimitEvent, ResultError, ResultMessage,
                                  TextBlock, ThinkingBlock, ToolResultBlock, ToolUseBlock, UserMessage,
                                  create_sdk_mcp_server, query, tool)

    def sdk_tool(fn):
        schema = tool_schema(fn)
        @tool(fn.__name__, (fn.__doc__ or fn.__name__).strip(), schema)
        async def handler(args):
            try:
                out = await asyncio.to_thread(fn, **args)
            except Exception as e:  # a tool error is the agent's feedback, not a crash
                out = f"error: {type(e).__name__}: {e}"
            return {"content": [{"type": "text", "text": str(out)}]}
        return handler

    sdk_tools = [sdk_tool(t) for t in tools]
    server = create_sdk_mcp_server("pack", tools=sdk_tools)
    opts = ClaudeAgentOptions(
        tools=[], mcp_servers={"pack": server}, allowed_tools=[f"mcp__pack__{t.__name__}" for t in tools],
        system_prompt=system, model=model.split(":", 1)[-1], max_turns=max_turns, effort=effort,
        thinking={"type": "adaptive", "display": "summarized"}, max_budget_usd=max_usd, setting_sources=[], cwd=_cwd(),
        extra_args={"no-session-persistence": None},
        env={"DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    steps, rejected, result = 0, None, None
    try:
        async for m in query(prompt=task, options=opts):
            if on_event and isinstance(m, AssistantMessage):
                for b in m.content:
                    if isinstance(b, ThinkingBlock) and b.thinking.strip():
                        on_event({"type": "thinking", "text": b.thinking})
                    elif isinstance(b, TextBlock) and b.text.strip():
                        on_event({"type": "text", "text": b.text})
                    elif isinstance(b, ToolUseBlock):
                        on_event({"type": "tool_call", "name": b.name.removeprefix("mcp__pack__"), "args": b.input})
            elif on_event and isinstance(m, UserMessage) and isinstance(m.content, list):
                for b in m.content:
                    if isinstance(b, ToolResultBlock):
                        body = b.content if isinstance(b.content, str) else " ".join(
                            x.get("text", "") for x in (b.content or []) if isinstance(x, dict))
                        on_event({"type": "tool_result", "name": "", "text": body})
            if isinstance(m, AssistantMessage):
                steps += 1
                if on_step:
                    on_step(steps, ", ".join(b.name.removeprefix("mcp__pack__") for b in m.content
                                             if isinstance(b, ToolUseBlock)) or "done")
            elif isinstance(m, RateLimitEvent) and m.rate_limit_info.status == "rejected":
                rejected = m.rate_limit_info
            elif isinstance(m, ResultMessage):
                result = m
    except ResultError:
        if result is None:
            raise
    if result is None:
        raise RuntimeError("Claude Agent SDK returned no result")
    usage = usage_from_sdk(result.usage)
    if result.is_error and (rejected is not None or result.api_error_status == 429):
        ri = rejected
        raise PlanRateLimited(ri.resets_at if ri else None, ri.rate_limit_type if ri else None,
                              ((result.result or "") + " ".join(result.errors or []))[:200])
    return steps, usage, result.subtype or ("error" if result.is_error else "success")
