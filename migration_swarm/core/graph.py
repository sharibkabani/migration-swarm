"""The run graph (LangGraph). Core orchestration only; every migration-specific step is a pack call.

analyze -> plan -> setup -> migrate -> finalize -> report

migrate schedules units by dependency: a unit starts once every unit it imports is resolved (up to
`concurrency` at once) and runs its own ladder; shared-type requests are merged by the steward before the
requesting unit's dependents start. Progress is saved per unit (units.json) so a resume continues mid-migration.

Retry/escalation ladder per unit (attempt index a, N = retries_before_escalation):
  a <= N      worker model (initial try + N retries), with the exact rejection reasons
  a == N + 1  escalation model
  a == N + 2  escalation model in "degraded" mode (pack lifts some escape budgets)
  then        unit is marked failed and left untouched (still JS); never silently dropped.
"""

from __future__ import annotations

import asyncio
import collections
import json
import re
import operator
import time
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from migration_swarm.core import planner, report as report_mod, runs
from migration_swarm.core.budget import BudgetExceeded, TokenCapExceeded
from migration_swarm.core import configure, fixer, lessons, plansummary
from migration_swarm.core.plan_llm import PlanLimitReached
from migration_swarm.core.context import RunContext


CUT_OFF = "the reply was cut off at the output token limit"


def first_set(a: Any, b: Any) -> Any:
    return a if a else b


class RunState(TypedDict, total=False):
    analysis: dict
    layers: list[list[str]]
    unit_files: dict[str, list[str]]
    units: dict[str, dict]
    setup: dict
    steward_log: Annotated[list, operator.add]
    stop_reason: Annotated[str | None, first_set]
    final: dict
    started_at: float
    replans: int


def ladder(attempt: int, n: int, escalate: bool = True, hard: bool = False) -> tuple[str, bool] | None:
    """(model_role, degraded) for an attempt index, or None when the unit has exhausted the ladder.
    escalate=False: worker rungs only (a tail agent finishes what the workers cannot).
    hard=True (triage judged the unit beyond the cheap model): with a tail agent, no worker attempt at all, the
    agent iterates with the checks; strong one-shots on such units failed and cost the most (a replay on yup: $2.28
    of failed Sonnet one-shots on three files). Without a tail agent: two strong attempts."""
    if hard:
        if not escalate:  # straight to the tail agent: the cheap model's one attempt never produced usable output
            return None   # on a hard unit in the pilot runs (cut off, no code block), and cost minutes
        return ("escalation", attempt == 1) if attempt <= 1 else None
    if not escalate:  # the last worker rung may use the lifted (degraded) budgets, e.g. a few more casts
        return ("worker", attempt == n) if attempt <= n else None
    if attempt <= n:
        return "worker", False
    if attempt == n + 1:
        return "escalation", False
    if attempt == n + 2:
        return "escalation", True
    return None


TRIAGE_SYSTEM = """You are the lead engineer planning a code migration: {description}. Cheap, fast models will convert the units below in parallel, one unit each, seeing only their own unit plus the declarations of what it imports. A strong model takes the units marked hard.

Decide, from the facts given (the migration's rules, sizes, how many units depend on each, patterns found, inferred declarations, installed packages and their types):
1. Which units are hard for a cheap model: typically large units, units many others depend on (their types become everyone's contract), and units with patterns that are tricky to type or translate. Mark at most {max_hard} units hard; most units should not be.
2. Guidance that makes the cheap models succeed: which installed libraries' types or APIs to use, conventions to keep consistent across units, and pitfalls you can see. Be concrete and short. Only state what you are confident about. A deterministic judge enforces the rules given below; never suggest anything they forbid. Never state import paths or specifiers: each worker is given the exact import line for its own location.

Reply with one JSON object only:
{{"global": "<guidance for every unit, at most ~12 short lines>", "units": {{"<unit id>": {{"hard": true|false, "notes": "<unit-specific guidance, or empty>"}}}}}}
List only units that are hard or need notes."""


REPLAN_SYSTEM = """You are the lead engineer of a code migration: {description}. Cheap models converted most units in parallel and a strong agent then worked on the rest, but the units below still fail. Each one gets one more round: the cheap models again, with your new guidance, then the strong agent.

Look for the cause in the plan, not in single lines: a shared type or contract that is wrong or missing, a convention the units contradict each other on, a unit that needs the strong model from the start, or guidance that misled the workers. Repeated failures and units reopened again and again (one unit's change breaking another) point at the plan.

Reply with one JSON object only:
{{"global": "<revised guidance for every unit, or empty to keep the current one>", "units": {{"<unit id>": {{"hard": true|false, "notes": "<what to do differently>"}}}}, "contract": "<the complete revised contract file, or empty to keep it>"}}
Mark at most {max_hard} units hard. Never state import paths. A revised contract must keep every name other units already use; it is rejected if anything stops compiling."""


def parse_brief(text: str, uids: set[str], max_hard: int) -> dict | None:
    """The triage reply as {"global": str, "units": {uid: {"hard": bool, "notes": str}}}; unknown units dropped,
    hard units capped at max_hard (first listed wins). None if there is no JSON object."""
    m = re.search(r"\{.*\}", text, re.S)
    try:
        raw = json.loads(m.group(0)) if m else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return None
    units, hard = {}, 0
    for uid, v in (raw.get("units") or {}).items():
        if uid not in uids or not isinstance(v, dict):
            continue
        h = bool(v.get("hard")) and hard < max_hard
        hard += h
        units[uid] = {"hard": h, "notes": str(v.get("notes") or "")[:1500]}
    return {"global": str(raw.get("global") or "")[:3000], "units": units}


def rung(u: dict) -> int:
    """Position on the ladder: attempts made, minus rungs given back to repair a unit a later acceptance broke."""
    return u["attempts"] - u.get("rewind", 0)


def retry_context(history: list[dict], seed: dict | None = None) -> dict | None:
    if not history:
        return seed
    previous = seed["previous"] if seed else None
    reasons = list(seed["reasons"]) if seed else []
    for entry in history:
        if entry.get("output_files"):
            previous = entry["output_files"]
            reasons = []
        reasons.extend(entry["reasons"])
    return {"previous": previous, "reasons": list(dict.fromkeys(reasons))}



def build(ctx: RunContext, pack) -> StateGraph:
    cfg = ctx.cfg
    n_retries = int(cfg["retries_before_escalation"])
    # With a tail agent available, units the cheap workers cannot finish go to it instead of one-shot
    # escalations (measured: most escalation replies were unusable, and they were ~80% of spend).
    tail_agent = bool(getattr(pack, "fixer", None)) and (cfg.get("fixer") or {}).get("enabled", True) \
        and getattr(ctx.llm, "backend", "api") in ("api", "plan")
    escalate = not tail_agent or bool((cfg.get("fixer") or {}).get("escalate_first", False))
    last_rung = n_retries + (2 if escalate else 0)

    def status(**kw):
        runs.write_status(ctx, **kw)

    def cancelled() -> bool:
        return (ctx.run_dir / "CANCEL").exists()

    # ---- nodes ---------------------------------------------------------------------------
    def analyze_node(state: RunState) -> dict:
        status(phase="analyze")
        ctx.emit("phase", phase="analyze", detail="installing dependencies and mapping imports")
        ctx.log("analyze")
        a = pack.analyze(ctx)
        ctx.log(f"analyze: {len(a['files'])} files, {a['total_loc']} LOC, {len(a['cycles'])} cycles")
        return {"analysis": a, "started_at": time.time()}

    def plan_node(state: RunState) -> dict:
        a = state["analysis"]
        layers = planner.plan_layers(a["files"], {k: set(v) for k, v in a["edges"].items()})
        unit_files = {u.id: list(u.files) for layer in layers for u in layer}
        units = {uid: {"status": "pending", "attempts": 0, "history": [], "layer": k}
                 for k, layer in enumerate(layers) for uid in (u.id for u in layer)}
        ctx.log(f"plan: {len(unit_files)} units in {len(layers)} layers: " + ", ".join(str(len(l)) for l in layers))
        (ctx.run_dir / "plan.json").write_text(json.dumps({"layers": [[u.id for u in l] for l in layers],
                                                           "unit_files": unit_files}, indent=1))
        status(phase="plan", layers=len(layers), units=len(unit_files))
        ctx.emit("phase", phase="plan", detail=f"{len(unit_files)} units in {len(layers)} layers")
        plansummary.write(ctx, plansummary.build(ctx, a, [[u.id for u in l] for l in layers], unit_files))
        return {"layers": [[u.id for u in l] for l in layers], "unit_files": unit_files, "units": units}

    async def config_node(state: RunState) -> dict:
        """Optional (pack hooks config_task / config_check): the strong agent makes the config, dependency and
        infrastructure changes the migration needs, before setup installs and baselines. Committed only if the
        pack's check passes; reverted otherwise."""
        task = await asyncio.to_thread(pack.config_task, ctx, state["analysis"]) if getattr(pack, "config_task", None) else None
        if not task:
            return {}
        status(phase="config")
        ctx.emit("phase", phase="config", detail="agent makes the config and dependency changes")
        cap = fixer.agent_cap(ctx, "escalation", float((cfg.get("config_agent") or {}).get("max_usd", 0.5)))
        if cap < 0.1:
            ctx.log("config: skipped, no budget left")
            return {}
        check = (lambda: pack.config_check(ctx)) if getattr(pack, "config_check", None) else (lambda: "")
        tools, changed = configure.file_tools(ctx, list(task["files"]), check)
        text = (f"Goal: {task['goal']}\nFiles you may change: {', '.join(task['files'])}"
                + (f"\n\n{task['notes']}" if task.get("notes") else ""))
        try:
            await fixer.run_agent(ctx, name="config", system=configure.SYSTEM, task=text, tools=tools, cap=cap)
        except BudgetExceeded as e:
            configure.revert(ctx, changed)
            return {"stop_reason": "plan_limit" if isinstance(e, PlanLimitReached) else "budget"}
        if not changed:
            ctx.log("config: no changes")
            return {}
        problems = await asyncio.to_thread(check)
        if problems:
            ctx.log(f"config: check failed, changes reverted: {problems[:300]}")
            configure.revert(ctx, changed)
            return {}
        ctx.commit("migration-swarm: config changes", "\n".join(sorted(changed)), paths=tuple(sorted(changed)))
        ctx.log(f"config: committed {sorted(changed)}")
        return {}

    def setup_node(state: RunState) -> dict:
        status(phase="setup")
        ctx.emit("phase", phase="setup", detail="toolchain and baseline tests")
        try:
            info = pack.setup(ctx)
        except Exception as e:  # setup failure: stop before spending anything
            ctx.log(f"setup failed: {e}")
            ctx.emit("phase", phase="setup_failed", detail=str(e)[:300])
            return {"setup": {"error": str(e)}, "stop_reason": "setup_failed"}
        return {"setup": info}

    # Dependency-driven scheduling: every unit starts as soon as the units it imports are resolved (not when
    # a whole layer is), and runs its own ladder (write -> judge -> retry -> escalate). Judging edits the shared
    # clone, so it is serialized; so is the steward, which rewrites the shared types file.
    judge_lock = asyncio.Lock()
    steward_lock = asyncio.Lock()
    status_of: dict[str, str] = {}

    async def attempt(uid: str, files: list[str], setup: dict, n: int, model_role: str, degraded: bool,
                      retry: dict | None) -> dict:
        """One LLM attempt for a unit -> a candidate (or an error marker)."""
        if cancelled():
            return {"error": "cancelled"}
        role = "worker" if model_role == "worker" else "escalation"
        system, user = await asyncio.to_thread(pack.worker_prompt, ctx, setup, files, retry, degraded)
        if g := guidance([uid]):  # part of the cached prefix: the same on every attempt
            user = [g + "\n\n" + user[0], *user[1:]] if isinstance(user, list) else [g, user]
        ctx.emit("agent_start", agent=uid, role=role, unit=uid, files=files, model=ctx.llm.model_for(model_role),
                 attempt=n, degraded=degraded)
        started = time.monotonic()
        try:
            # OUTPUT_EXPANSION: the target text's size relative to the source (a Rust port runs 2-3x the Python).
            # After a cut-off reply the retry gets the full cap: the same budget would only be cut off again.
            size = sum((ctx.workdir / f).stat().st_size for f in files if (ctx.workdir / f).exists())
            size = int(size * getattr(pack, "OUTPUT_EXPANSION", 1))
            if CUT_OFF in (retry or {}).get("reasons", []):
                size = 0
            r = await ctx.llm.complete(role, system, user, key=uid, model_role=model_role,
                                       expected_output_chars=size or None)
        except BudgetExceeded as e:
            ctx.log(f"budget: {e}")
            why = "plan_limit" if isinstance(e, PlanLimitReached) else "budget"
            ctx.emit("agent_done", agent=uid, unit=uid, error=why)
            return {"error": why}
        except TokenCapExceeded as e:
            ctx.emit("agent_done", agent=uid, unit=uid, error="token cap")
            return {"error": "token_cap", "detail": str(e)}
        except Exception as e:  # API failure after SDK retries: count as a failed attempt, keep going
            ctx.log(f"worker {uid}: LLM error {type(e).__name__}: {e}")
            elapsed = round(time.monotonic() - started, 3)
            ctx.emit("agent_done", agent=uid, unit=uid, error=f"{type(e).__name__}: {e}"[:200], model_call_s=elapsed)
            return {"error": "llm_error", "detail": f"{type(e).__name__}: {e}"[:500], "attempt": n,
                    "model_call_s": elapsed}
        elapsed = round(time.monotonic() - started, 3)
        runs.write_status(ctx)  # persist spend now, so a crash before judging still counts this call
        replies = ctx.run_dir / "replies"  # raw replies: the only way to debug unparseable output after the fact
        replies.mkdir(exist_ok=True)
        (replies / f"{uid.replace('/', '__')}.{n}.txt").write_text(f"stop_reason: {r.stop_reason}\n\n{r.text}")
        outcomes = {}
        out_files, requests, problems = pack.parse_worker_output(r.text, files, (retry or {}).get("previous"),
                                                                 outcomes=outcomes)
        if r.stop_reason == "max_tokens":
            problems.append(CUT_OFF)
        ctx.emit("agent_done", agent=uid, unit=uid, cost_usd=r.cost_usd, stop_reason=r.stop_reason,
                 tokens=r.usage.prompt_tokens + r.usage.output_tokens, problems=problems[:2],
                 output_by_file=outcomes, model_call_s=elapsed)
        return {"files": out_files, "problems": problems, "requests": requests, "model": r.model, "cost": r.cost_usd,
                "attempt": n, "degraded": degraded, "model_call_s": elapsed}

    def needs_judge(c: dict) -> bool:
        return not c.get("error") and not (c["problems"] and not c["files"])

    def settle(uid: str, u: dict, c: dict, unit_files: dict, k: int, accepted_units: list[str],
               verdict: dict | None = None) -> tuple[dict, list]:
        """Apply one candidate to its unit: record errors, or judge it (or use `verdict` from a batch).
        Returns (unit, shared-type requests)."""
        u = dict(u)
        if "model_call_s" in c:
            u["model_call_s"] = round(u.get("model_call_s", 0) + c["model_call_s"], 3)
        requests: list = []
        if c.get("error") == "token_cap":
            u["status"] = "failed"
            u["history"] = [*u["history"], {"attempt": u["attempts"], "reasons": [c["detail"]]}]
        elif c.get("error") == "llm_error" or (c["problems"] and not c["files"]):
            u["attempts"] += 1
            u["history"] = [*u["history"], {"attempt": c["attempt"], "model": c.get("model"),
                                            "reasons": [c["detail"]] if c.get("error") else c["problems"],
                                            "output_files": None}]
        else:
            if verdict is None:
                ctx.emit("judge_start", layer=k, units=[uid])
                verdict = pack.judge(ctx, setup_of["setup"], unit_files, {uid: c}, accepted_units, k)[uid]
            v = verdict
            reasons = [*c["problems"], *v["reasons"]] if not v["accepted"] else v["reasons"]
            u["history"] = [*u["history"], {"attempt": c["attempt"], "model": c["model"], "degraded": c["degraded"],
                                            "reasons": reasons, "escapes": v["escapes"],
                                            "output_files": c["files"] if not v["accepted"] else None}]
            u["attempts"] += 1
            if v["accepted"]:
                u["status"] = "degraded" if c["degraded"] else "accepted"
                u["escapes"] = v["escapes"]
                u["model"] = c["model"]
                requests = [{**r, "from": uid} for r in c.get("requests", [])]
                ctx.emit("verdict", unit=uid, files=unit_files[uid], attempt=u["attempts"], status=u["status"],
                         reasons=reasons[:3])
                # files this acceptance broke elsewhere: {source path: {"reasons": [...], "files": {path: text}}}
                u["_collateral"] = v.get("collateral") or {}
                return u, requests
        if u["status"] == "pending" and ladder(rung(u), n_retries, escalate, is_hard(uid)) is None:
            u["status"] = "failed"
            ctx.log(f"unit {uid}: failed after {u['attempts']} attempts; left unmigrated")
        ctx.emit("verdict", unit=uid, files=unit_files[uid], attempt=u["attempts"],
                 status="failed" if u["status"] == "failed" else "rejected",
                 reasons=(u["history"][-1]["reasons"] if u["history"] else [])[:3])
        return u, requests

    setup_of: dict = {}

    def brief() -> dict:
        return (setup_of.get("setup") or {}).get("brief") or {}

    def is_hard(uid: str) -> bool:
        return bool(((brief().get("units") or {}).get(uid) or {}).get("hard"))

    def guidance(uids: list[str]) -> str:
        """The triage brief for these units, given to workers and the tail agent (empty without a brief)."""
        b = brief()
        notes = [f"- {u}: {(b.get('units') or {}).get(u, {}).get('notes')}" for u in uids
                 if (b.get("units") or {}).get(u, {}).get("notes")]
        learned = lessons.read(ctx.migration) if cfg.get("lessons", True) else ""
        out = ("Lessons from earlier runs of this migration:\n" + learned) if learned else ""
        if b.get("global") or notes:
            out += ("\n\n" if out else "") + ("Guidance from the lead engineer who planned this migration:\n"
                                                 + (b.get("global") or "") + ("\n" + "\n".join(notes) if notes else ""))
        return out

    async def steward_step(setup: dict, reqs: list, uid: str) -> tuple[list, str | None]:
        """Merge one unit's shared-type requests before anything that imports it starts. -> (log, stop reason)."""
        log: list = []
        reasons = None
        async with steward_lock:
            ctx.emit("agent_start", agent="__steward__", role="steward", unit="shared types", files=[],
                     model=ctx.llm.model_for("steward"), attempt=0, degraded=False)
            for n in range(2):
                system, user = pack.steward_prompt(ctx, setup, reqs, reasons)
                try:
                    r = await ctx.llm.complete("steward", system, user, key="__steward__")
                except BudgetExceeded as e:
                    ctx.log(f"budget: {e}")
                    ctx.emit("agent_done", agent="__steward__", unit="shared types", error="budget")
                    return log, "plan_limit" if isinstance(e, PlanLimitReached) else "budget"
                except Exception as e:  # an API failure after retries: give up on these requests, keep the run
                    reasons = [f"model call failed: {type(e).__name__}: {e}"[:300]]
                    continue
                async with judge_lock:
                    reasons = await asyncio.to_thread(pack.apply_steward, ctx, setup, r.text)
                log.append({"for": uid, "attempt": n, "requests": len(reqs), "rejected": reasons})
                if not reasons:
                    ctx.log(f"steward: merged {len(reqs)} shared-type requests from {uid}")
                    break
            else:
                ctx.log(f"steward: gave up on {len(reqs)} requests from {uid}: {reasons[:3]}")
            ctx.emit("agent_done", agent="__steward__", unit="shared types", error=None if not reasons else "rejected")
            ctx.emit("steward", requests=len(reqs), rejected=(reasons or [])[:3])
        return log, None

    async def contract_node(state: RunState) -> dict:
        """Optional pack step: the strong (steward) model designs the cross-unit contract (e.g. shared types)
        once, before the cheap workers start in parallel, so they agree on the types they share."""
        if not getattr(pack, "contract_prompt", None) or not cfg.get("contract", True):
            return {}
        setup = state["setup"]
        status(phase="contract")
        ctx.emit("phase", phase="contract", detail="strong model designs the shared contract")
        ctx.emit("agent_start", agent="__contract__", role="steward", unit="shared contract", files=[],
                 model=ctx.llm.model_for("steward"), attempt=0, degraded=False)
        reasons: list[str] = []
        for _ in range(2):
            system, user = await asyncio.to_thread(pack.contract_prompt, ctx, setup)
            if reasons:
                user += "\n\nYour previous version was rejected:\n" + "\n".join(f"- {r}" for r in reasons)
            try:
                r = await ctx.llm.complete("steward", system, user, key="__contract__")
            except BudgetExceeded as e:
                ctx.emit("agent_done", agent="__contract__", unit="shared contract", error="budget")
                return {"stop_reason": "plan_limit" if isinstance(e, PlanLimitReached) else "budget"}
            except Exception as e:  # optional step: an API failure after retries must not end the run
                reasons = [f"model call failed: {type(e).__name__}: {e}"[:300]]
                break
            reasons = await asyncio.to_thread(pack.apply_contract, ctx, setup, r.text)
            if not reasons:
                break
        ctx.log("contract: " + ("written" if not reasons else f"rejected twice, workers start without it: {reasons[:3]}"))
        ctx.emit("agent_done", agent="__contract__", unit="shared contract", error="rejected" if reasons else None)
        return {}

    async def triage_node(state: RunState) -> dict:
        """Optional (pack hook `triage_context`): the strong model reads a compact view of every unit, marks the
        ones beyond the cheap model as hard (they start on the strong model) and writes guidance for the workers:
        libraries, existing types and patterns to use, pitfalls. One call; the brief is part of every prompt."""
        tc = cfg.get("triage") or {}
        if not getattr(pack, "triage_context", None) or not tc.get("enabled", True):
            return {}
        setup, unit_files = state["setup"], state["unit_files"]
        status(phase="triage")
        ctx.emit("phase", phase="triage", detail="strong model picks the hard units and writes guidance")
        ctx.emit("agent_start", agent="__triage__", role="steward", unit="triage", files=[],
                 model=ctx.llm.model_for("steward"), attempt=0, degraded=False)
        view = await asyncio.to_thread(pack.triage_context, ctx, setup, unit_files)
        max_hard = max(1, int(len(unit_files) * float(tc.get("max_hard_share", 0.15))))
        try:
            r = await ctx.llm.complete("steward", TRIAGE_SYSTEM.format(description=pack.DESCRIPTION, max_hard=max_hard),
                                       view, key="__triage__")
        except BudgetExceeded as e:
            ctx.emit("agent_done", agent="__triage__", unit="triage", error="budget")
            return {"stop_reason": "plan_limit" if isinstance(e, PlanLimitReached) else "budget"}
        except Exception as e:  # optional step: an API failure after retries must not end the run
            ctx.log(f"triage: model call failed ({type(e).__name__}: {str(e)[:200]}); workers start without guidance")
            ctx.emit("agent_done", agent="__triage__", unit="triage", error="llm_error")
            return {}
        b = parse_brief(r.text, set(unit_files), max_hard)
        ctx.emit("agent_done", agent="__triage__", unit="triage", cost_usd=r.cost_usd, error=None if b else "unparseable")
        if not b:
            ctx.log("triage: reply was not a usable brief; workers start without guidance")
            return {}
        hard = [u for u, v in b["units"].items() if v.get("hard")]
        ctx.log(f"triage: {len(hard)} hard units {hard[:8]}; notes for {sum(1 for v in b['units'].values() if v.get('notes'))}")
        (ctx.run_dir / "brief.json").write_text(json.dumps(b, indent=1))
        return {"setup": {**setup, "brief": b}}

    async def lead_node(state: RunState) -> dict:
        """Hard units first (fixer.lead_hard): the strong tail agent converts the units triage marked hard, iterating
        with the judge, before any cheap worker starts. Other units then convert against their typed declarations
        instead of the old source (swarm only what splits cleanly; pilot runs failed the units inheriting from an
        untyped central one). A hard unit the lead does not finish gets its cheap attempt from the agent's draft."""
        fx = cfg.get("fixer") or {}
        setup_of["setup"] = state["setup"]
        hard = [uid for uid, u in state["units"].items() if u["status"] == "pending" and is_hard(uid)]
        if not hard or not tail_agent or not fx.get("lead_hard", True):
            return {}
        status(phase="lead")
        ctx.emit("phase", phase="lead", detail=f"strong agent converts {len(hard)} hard units before the workers start")
        units = dict(state["units"])
        # One agent pass per hard unit, each with its own cap: one pass for all of them spent its cap on the first
        # big module and finished neither (sqlparse: sql.py + keywords.py, 0 of 2). Dependencies first.
        for uid in sorted(hard, key=lambda x: units[x].get("layer", 0)):
            try:
                verdicts = await fixer.run(ctx, pack, state["setup"], state["unit_files"], [uid], units,
                                           [x for x in hard if units[x]["status"] == "accepted"],
                                           guidance=guidance([uid]), max_usd=float(fx.get("lead_max_usd", 1.0)))
            except BudgetExceeded as e:
                ctx.log(f"lead: stopped: {e}")
                return {"stop_reason": "plan_limit" if isinstance(e, PlanLimitReached) else "budget"}
            except Exception as e:  # a bonus pass: the workers and the tail agent still run
                ctx.log(f"lead: {uid} crashed, the workers try it: {type(e).__name__}: {e}")
                continue
            v = verdicts.get(uid)
            if v is None:
                continue
            u = units[uid]
            entry = {"attempt": u["attempts"], "model": "agent:lead", "reasons": v["reasons"], "escapes": v["escapes"],
                     "output_files": None if v["accepted"] else v.get("files")}  # not an attempt: the ladder still runs
            units[uid] = {**u, "history": [*u["history"], entry],
                          **({"status": "accepted", "model": "agent:lead", "escapes": v["escapes"]} if v["accepted"] else {})}
            ctx.emit("verdict", unit=uid, files=state["unit_files"][uid], attempt=0,
                     status="accepted" if v["accepted"] else "rejected", reasons=v["reasons"][:3])
        (ctx.run_dir / "units.json").write_text(json.dumps(units))
        ctx.log(f"lead: {sum(1 for u in hard if units[u]['status'] == 'accepted')} of {len(hard)} hard units accepted")
        return {"units": units}

    async def replan_node(state: RunState) -> dict:
        """Failure -> re-plan (config replan.max_rounds, default 0): when units still fail after the tail agent, the
        strong model sees their errors and how often they were reopened, then revises the plan: guidance, hard
        units, and optionally the contract (pack hooks contract_text / apply_contract). The failed units then get
        a fresh round. A local repair loop cannot fix a bad plan; this can."""
        rp = cfg.get("replan") or {}
        done = int(state.get("replans", 0))
        units = dict(state["units"])
        failed = [uid for uid, u in units.items() if u["status"] == "failed"]
        left = ctx.meter.budget_usd - ctx.meter.spent_usd - ctx.meter.reserved_usd
        if state.get("stop_reason") or not failed or done >= int(rp.get("max_rounds", 0)) \
                or left < float(rp.get("min_usd", 0.75)):
            return {}
        setup = dict(state["setup"])
        setup_of["setup"] = setup
        status(phase="replan")
        ctx.emit("phase", phase="replan", detail=f"lead re-plans {len(failed)} failing units")
        evidence = []
        for uid in failed:
            hist = units[uid]["history"]
            reopened = sum(1 for h in hist if h.get("model") == "collateral")
            last = [r[:300] for h in hist[-3:] for r in h["reasons"][:4]]
            evidence.append(f"### {uid} ({len(hist)} attempts, reopened {reopened} times)\n" + "\n".join(f"- {r}" for r in last))
        b = brief()
        contract = pack.contract_text(ctx, setup) if getattr(pack, "contract_text", None) else None
        view = ("Current guidance:\n" + (b.get("global") or "(none)") + "\n\nFailing units:\n" + "\n\n".join(evidence)
                + (f"\n\nCurrent contract:\n```\n{contract}\n```" if contract else ""))
        max_hard = max(1, int(len(state["unit_files"]) * float((cfg.get("triage") or {}).get("max_hard_share", 0.15))))
        try:
            r = await ctx.llm.complete("steward", REPLAN_SYSTEM.format(description=pack.DESCRIPTION, max_hard=max_hard),
                                       view, key="__replan__")
        except BudgetExceeded as e:
            return {"stop_reason": "plan_limit" if isinstance(e, PlanLimitReached) else "budget"}
        except Exception as e:  # an API failure after retries: keep the result
            ctx.log(f"replan: model call failed ({type(e).__name__}); keeping the result")
            return {"replans": done + 1}
        new = parse_brief(r.text, set(state["unit_files"]), max_hard)
        if new is None:
            ctx.log("replan: reply was not a usable plan; keeping the result")
            return {"replans": done + 1}
        merged = {"global": new["global"] or b.get("global", ""),
                  "units": {**(b.get("units") or {}), **new["units"]}}
        m = re.search(r"\{.*\}", r.text, re.S)
        revised = str((json.loads(m.group(0)) if m else {}).get("contract") or "").strip()
        if revised and getattr(pack, "apply_contract", None):
            why = await asyncio.to_thread(pack.apply_contract, ctx, setup, "```ts\n" + revised + "\n```"
                                          if "```" not in revised else revised)
            ctx.log("replan: contract revised" if not why else f"replan: revised contract rejected, kept: {why[:3]}")
        for uid in failed:  # a fresh round: back to the first rung, history kept (retries start from the last draft)
            u = units[uid]
            units[uid] = {**u, "status": "pending", "rewind": u["attempts"]}
        (ctx.run_dir / "units.json").write_text(json.dumps(units))
        (ctx.run_dir / f"brief.replan{done + 1}.json").write_text(json.dumps(merged, indent=1))
        ctx.log(f"replan: round {done + 1}: {len(failed)} units get another round; hard: "
                f"{[u for u, v in merged['units'].items() if v.get('hard')][:8]}")
        return {"units": units, "setup": {**setup, "brief": merged}, "replans": done + 1}

    async def migrate_node(state: RunState) -> dict:
        setup, unit_files = state["setup"], state["unit_files"]
        setup_of["setup"] = setup
        units = {uid: dict(u) for uid, u in state["units"].items()}
        saved = ctx.run_dir / "units.json"
        if saved.exists():  # resuming mid-migration: keep every unit's progress (accepted work is in git)
            units.update(json.loads(saved.read_text()))
        file_unit = {f: uid for uid, fs in unit_files.items() for f in fs}
        edges = state["analysis"]["edges"]
        deps = {uid: {file_unit[d] for f in fs for d in edges.get(f, []) if file_unit.get(d, uid) != uid}
                for uid, fs in unit_files.items()}
        status_of.clear()
        status_of.update({uid: u["status"] for uid, u in units.items()})
        resolved = {uid: asyncio.Event() for uid in units}
        for uid, u in units.items():
            if u["status"] != "pending":
                resolved[uid].set()
        completed_at = {}
        sem = asyncio.Semaphore(int(ctx.cfg["concurrency"]))
        stop: dict = {"reason": None}
        steward_log: list = []

        def save() -> None:
            saved.write_text(json.dumps(units))
            counts = collections.Counter(status_of.values())
            status(phase="migrate", units_done=len(status_of) - counts["pending"],
                   units_by_status={st: counts[st] for st in ("pending", "accepted", "degraded", "failed")})

        def halt(reason: str) -> None:
            stop["reason"] = stop["reason"] or reason
            for ev in resolved.values():  # wake units waiting on imports; they see the stop and return
                ev.set()

        optimistic = ctx.cfg.get("schedule", "deps") == "optimistic"
        batch_max = int(ctx.cfg.get("judge_batch_max", 8))
        spawned: set = set()

        shared_repairs = {"n": 0}

        async def repair_shared(path: str, info: dict, by: str) -> None:
            """A collateral entry that is no unit (a shared file, e.g. shared types) broke: the steward repairs it."""
            if shared_repairs["n"] >= int(cfg.get("max_shared_repairs", 3)):
                return
            shared_repairs["n"] += 1
            ctx.log(f"{path}: broken by accepting {by}; asking the steward to repair it")
            req = [{"name": "(repair)", "definition": "", "reason": f"`{path}` no longer type-checks after other modules "
                    "were migrated. Fix these errors; keep every name other modules import:\n" + "\n".join(info["reasons"][:20])}]
            log, why = await steward_step(setup, req, by)
            steward_log.extend(log)
            if why:
                halt(why)

        def reopen(collateral: dict, by: str) -> None:
            """Optimistic mode: an accepted unit broken by a later acceptance gets another attempt (edits on its
            accepted text, with the new errors). A unit with no ladder step left gets up to max_repairs more
            escalation attempts; past that it stays accepted and finalize reports the errors."""
            for path in [f for f in collateral if f not in file_unit]:
                spawned.add(asyncio.create_task(repair_shared(path, collateral[path], by)))
            for uid in {file_unit[f] for f in collateral if f in file_unit} - {by}:
                u = units[uid]
                if u["status"] not in ("accepted", "degraded") or u.get("repairs", 0) >= int(cfg.get("max_repairs", 2)):
                    continue
                # out of rungs: step back to the strongest one (escalation if enabled, else the last worker rung)
                target = 0 if is_hard(uid) else min(n_retries + 1, last_rung)
                back = rung(u) - target if ladder(rung(u), n_retries, escalate, is_hard(uid)) is None else 0
                fs = [f for f in unit_files[uid] if f in collateral]
                units[uid] = {**u, "status": "pending", "repairs": u.get("repairs", 0) + 1,
                              "rewind": u.get("rewind", 0) + back, "history": [*u["history"], {
                    "attempt": u["attempts"], "model": "collateral", "reasons": [r for f in fs for r in collateral[f]["reasons"]],
                    "output_files": {p: t for f in fs for p, t in collateral[f]["files"].items()}}]}
                status_of[uid] = "pending"
                ctx.log(f"unit {uid}: reopened; accepting {by} broke it")
                spawned.add(asyncio.create_task(run_unit(uid)))

        # Batch judging (a merge queue): candidates that arrive while the judge is busy are judged together in
        # one round (one type-check, one test run; the pack bisects only if tests fail). On yup, per-candidate
        # judging kept the judge busy 62% of the migrate phase while workers queued for it.
        queue: list = []
        judging = {"on": False}
        loop = asyncio.get_running_loop()

        async def judged(uid: str, u: dict, c: dict) -> tuple[dict, list]:
            fut = loop.create_future()
            queue.append((uid, u, c, fut))
            if not judging["on"]:
                judging["on"] = True
                spawned.add(asyncio.create_task(judge_loop()))
            return await fut

        def settle_batch(batch: list, accepted: list[str]) -> list:
            need = {uid: c for uid, _, c, _ in batch if needs_judge(c)}
            verdicts = {}
            if need:
                k = min(units[uid].get("layer", 0) for uid in need)
                ctx.emit("judge_start", layer=k, units=list(need))
                verdicts = pack.judge(ctx, setup_of["setup"], unit_files, need, accepted, k)
            return [settle(uid, u, c, unit_files, u.get("layer", 0), accepted, verdicts.get(uid)) for uid, u, c, _ in batch]

        async def judge_loop() -> None:
            batch: list = []
            try:
                while queue:
                    batch = queue[:batch_max]
                    del queue[:len(batch)]
                    async with judge_lock:
                        accepted = [x for x, st in status_of.items() if st in ("accepted", "degraded")]
                        results = await asyncio.to_thread(settle_batch, batch, accepted)
                        for (uid, _, _, _), (u, _) in zip(batch, results):
                            collateral = u.pop("_collateral", None)
                            units[uid] = u
                            status_of[uid] = u["status"]
                            if optimistic and collateral:
                                reopen(collateral, uid)
                        save()
                    for (_, _, _, fut), res in zip(batch, results):
                        fut.set_result(res)
                    batch = []
            except BaseException as e:
                for _, _, _, fut in batch + queue:
                    if not fut.done():
                        fut.set_exception(e)
                queue.clear()
                raise
            finally:
                judging["on"] = False  # no await between the empty-queue check and here: nothing can be missed

        async def run_unit(uid: str) -> None:
            waiting_since = time.monotonic()
            pending_deps = [] if optimistic else [d for d in deps[uid] if not resolved[d].is_set()]
            for d in pending_deps:
                await resolved[d].wait()
            if stop["reason"]:
                return
            ready_at = time.monotonic()
            last_dependency = max(pending_deps, key=completed_at.__getitem__, default=None)
            requests: list = []
            async with sem:
                ctx.emit("unit_start", unit=uid, last_dependency=last_dependency,
                         dependency_wait_s=round(ready_at - waiting_since, 3),
                         slot_wait_s=round(time.monotonic() - ready_at, 3))
                u = units[uid]
                drafts = setup.get("initial_drafts", {})
                seed = None
                if all(f in drafts for f in unit_files[uid]):
                    seed = {"inferred": True, "previous": {}, "reasons": []}
                    for f in unit_files[uid]:
                        seed["previous"].update(drafts[f]["files"])
                        seed["reasons"].extend(drafts[f]["reasons"])
                while not stop["reason"] and u["status"] == "pending" and (step := ladder(rung(u), n_retries, escalate, is_hard(uid))):
                    if u["attempts"] == 0 and seed and not seed["reasons"]:
                        c = {"files": seed["previous"], "problems": [], "requests": [], "model": "deterministic",
                             "cost": 0.0, "attempt": 0, "degraded": False}
                    else:
                        retry = retry_context(u["history"], seed)
                        c = await attempt(uid, unit_files[uid], setup, u["attempts"], step[0], step[1], retry)
                    if c.get("error") in ("budget", "cancelled", "plan_limit"):  # not an attempt; unit stays pending
                        halt(c["error"])
                        return
                    u, new = await judged(uid, u, c)
                    requests += new
            if stop["reason"]:
                return
            if u["status"] == "pending":  # no rung for it (a hard unit, with a tail agent): hand it to the agent
                u = {**u, "status": "failed", "history": [*u["history"], {
                    "attempt": u["attempts"], "model": "triage", "reasons": ["hard unit: finished by the tail agent"]}]}
                units[uid], status_of[uid] = u, "failed"
                save()
                ctx.emit("verdict", unit=uid, files=unit_files[uid], attempt=u["attempts"], status="failed",
                         reasons=["hard unit: finished by the tail agent"])
            if requests:
                log, why = await steward_step(setup, requests, uid)
                steward_log.extend(log)
                if why:
                    halt(why)
                    return
            completed_at[uid] = time.monotonic()
            resolved[uid].set()

        ctx.emit("phase", phase="migrate", detail=f"{len(units)} units; each starts when the files it imports are done")
        save()
        # hard units first: they hold the semaphore's first slots, and units that import them need their types
        first = sorted((uid for uid, u in units.items() if u["status"] == "pending"), key=lambda x: not is_hard(x))
        live = {asyncio.create_task(run_unit(uid)) for uid in first}
        try:
            while live or spawned:  # reopened units add tasks while others run
                live |= spawned
                spawned.clear()
                done, live = await asyncio.wait(live, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    t.result()
        except BaseException:
            for t in live | spawned:
                t.cancel()
            await asyncio.gather(*live, *spawned, return_exceptions=True)
            raise
        return {"units": units, "steward_log": steward_log, "stop_reason": stop["reason"]}

    async def fixer_node(state: RunState) -> dict:
        """Optional tail agents: units the workers left failed go to a tool-using agent on the cheap model, then
        what is still failed to one on the strong model (config fixer.agents)."""
        fx = cfg.get("fixer") or {}
        if state.get("stop_reason") or not getattr(pack, "fixer", None) or not fx.get("enabled", True):
            return {}
        units = dict(state["units"])
        for role in fx.get("agents", ["escalation"]):
            residue = [uid for uid, u in units.items() if u["status"] == "failed"]
            if not residue:
                break
            status(phase="fixer")
            ctx.emit("phase", phase="fixer", detail=f"{role} agent finishes {len(residue)} units the workers could not")
            accepted = [uid for uid, u in units.items() if u["status"] in ("accepted", "degraded")]
            try:
                verdicts = await fixer.run(ctx, pack, state["setup"], state["unit_files"], residue, units, accepted,
                                           model_role=role, guidance=guidance(residue))
            except BudgetExceeded as e:  # out of budget or plan time: a clean stop, resumable after more of either
                ctx.log(f"fixer: {role} agent stopped: {e}")
                return {"units": units, "stop_reason": "plan_limit" if isinstance(e, PlanLimitReached) else "budget"}
            except Exception as e:  # the tail agents are a bonus pass: never lose the workers' result to them
                ctx.log(f"fixer: {role} agent crashed, keeping the result so far: {type(e).__name__}: {e}")
                ctx.emit("agent_done", agent="__fixer__", unit="residue", error=f"{type(e).__name__}: {e}"[:200])
                continue
            for uid, v in verdicts.items():
                u = units[uid]
                was = u["status"]  # a previously accepted unit the agent edited keeps its status (it passed again)
                ok = was in ("accepted", "degraded") or v["accepted"]
                units[uid] = {**u, "status": was if was in ("accepted", "degraded") else "accepted" if v["accepted"] else "failed",
                              "attempts": u["attempts"] + 1,
                              "model": f"agent:{role}" if v["accepted"] and was not in ("accepted", "degraded") else u.get("model"),
                              "escapes": v["escapes"] if ok else u.get("escapes"),
                              "history": [*u["history"], {"attempt": u["attempts"], "model": f"agent:{role}",
                                                          "reasons": v["reasons"], "escapes": v["escapes"],
                                                          # a failed draft is where the next agent starts
                                                          "output_files": None if ok else v.get("files")}]}
                ctx.emit("verdict", unit=uid, files=state["unit_files"][uid], attempt=u["attempts"] + 1,
                         status=units[uid]["status"], reasons=v["reasons"][:3])
            (ctx.run_dir / "units.json").write_text(json.dumps(units))
        # Polish: with budget left (fixer.polish_max_usd), the strong agent tightens degraded units (which used the
        # lifted escape budgets) to the strict ones. A unit that fails polish is rolled back and stays degraded.
        # Polish dependencies first so callers can use the tightened implementations.
        degraded = sorted((uid for uid, u in units.items() if u["status"] == "degraded"),
                          key=lambda uid: (units[uid].get("layer", 0),
                                           sum(v for v in (units[uid].get("escapes") or {}).values()
                                               if isinstance(v, (int, float)))))
        polish_left = float(fx.get("polish_max_usd", 0.5))
        # correctness first: polish only once every unit is converted (budget goes to failures before quality)
        all_converted = not any(u["status"] == "failed" for u in units.values())
        for uid in degraded if fx.get("polish_degraded", False) and all_converted else []:
            if polish_left < 0.1 or state.get("stop_reason"):
                break
            ctx.emit("phase", phase="fixer", detail=f"agent tightens degraded unit {uid}")
            accepted = [x for x, u in units.items() if u["status"] in ("accepted", "degraded")]
            before = ctx.meter.spent_usd
            try:
                verdicts = await fixer.run(ctx, pack, state["setup"], state["unit_files"], [uid], units, accepted,
                                           guidance=guidance([uid]), keep=frozenset({uid}), max_usd=polish_left)
            except BudgetExceeded as e:
                ctx.log(f"fixer: polish stopped: {e}")
                break
            except Exception as e:
                ctx.log(f"fixer: polish of {uid} crashed, keeping it degraded: {type(e).__name__}: {e}")
                verdicts = {}
            polish_left -= ctx.meter.spent_usd - before
            v = verdicts.get(uid)
            if v and v["accepted"] and units[uid]["status"] == "degraded":
                units[uid] = {**units[uid], "status": "accepted", "escapes": v["escapes"], "model": "agent:polish"}
                ctx.emit("verdict", unit=uid, files=state["unit_files"][uid], attempt=units[uid]["attempts"],
                         status="accepted", reasons=[])
            (ctx.run_dir / "units.json").write_text(json.dumps(units))
        return {"units": units}

    def finalize_node(state: RunState) -> dict:
        status(phase="finalize")
        if state.get("stop_reason") == "setup_failed":
            return {"final": {"skipped": "setup failed"}}
        ctx.log("finalize")
        ctx.emit("phase", phase="finalize", detail="full type-check and test run, commit to branch")
        return {"final": pack.finalize(ctx, state["setup"])}

    async def report_node(state: RunState) -> dict:
        report_mod.write(ctx, pack, state)
        if cfg.get("lessons", True) and state.get("units"):
            first = next(iter(state["unit_files"].values()), [])  # the workers' rules, so no lesson contradicts them
            await lessons.update(ctx, state["units"],
                                 lambda: pack.worker_prompt(ctx, state["setup"], first, None, False)[0])
        status(phase="done", stop_reason=state.get("stop_reason"))
        ctx.emit("phase", phase="done", detail=state.get("stop_reason") or "complete")
        return {}

    g = StateGraph(RunState)
    g.add_node("analyze", analyze_node)
    g.add_node("plan", plan_node)
    g.add_node("config", config_node)
    g.add_node("setup", setup_node)
    g.add_node("contract", contract_node)
    g.add_node("triage", triage_node)
    g.add_node("lead", lead_node)
    g.add_node("migrate", migrate_node)
    g.add_node("fixer", fixer_node)
    g.add_node("replan", replan_node)
    g.add_node("finalize", finalize_node)
    g.add_node("report", report_node)
    g.add_edge(START, "analyze")
    g.add_edge("analyze", "plan")
    g.add_edge("plan", "config")
    g.add_conditional_edges("config", lambda s: "finalize" if s.get("stop_reason") else "setup", ["finalize", "setup"])
    g.add_conditional_edges("setup", lambda s: "finalize" if s.get("stop_reason") else "contract", ["finalize", "contract"])
    g.add_conditional_edges("contract", lambda s: "finalize" if s.get("stop_reason") else "triage", ["finalize", "triage"])
    g.add_conditional_edges("triage", lambda s: "finalize" if s.get("stop_reason") else "lead", ["finalize", "lead"])
    g.add_conditional_edges("lead", lambda s: "finalize" if s.get("stop_reason") else "migrate", ["finalize", "migrate"])
    g.add_edge("migrate", "fixer")
    g.add_edge("fixer", "replan")
    g.add_conditional_edges("replan", lambda s: "migrate" if not s.get("stop_reason") and any(
        u["status"] == "pending" for u in s["units"].values()) else "finalize", ["migrate", "finalize"])
    g.add_edge("finalize", "report")
    g.add_edge("report", END)
    return g


RESUMABLE_STOPS = ("cancelled", "budget", "plan_limit")


async def execute(ctx: RunContext, pack, *, resume: bool = False, approve=None) -> dict:
    """Run, or resume. Resume after a crash continues from the last checkpoint. Resume after a clean
    stop (cancel / budget) rewinds to the last checkpoint before the stop and continues from there."""
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    async with AsyncSqliteSaver.from_conn_string(str(ctx.run_dir / "checkpoints.sqlite")) as saver:
        # approve: async callable(state values after planning) -> bool. The run pauses before setup
        # (nothing spent yet) and continues only if it returns True.
        app = build(ctx, pack).compile(checkpointer=saver, interrupt_before=["config"] if approve else None)
        config = {"configurable": {"thread_id": ctx.run_id}, "max_concurrency": int(ctx.cfg["concurrency"]),
                  "recursion_limit": 100000}
        if not resume:
            out = await app.ainvoke({}, config=config)
            if approve is None:
                return out
            snap = await app.aget_state(config)
            if not await approve(snap.values):
                runs.write_status(ctx, phase="declined")
                ctx.emit("phase", phase="declined", detail="plan not approved; nothing was spent")
                return snap.values
            return await app.ainvoke(None, config=config)
        snap = await app.aget_state(config)
        if snap.next:  # crashed / killed mid-run: just continue
            ctx.log(f"resume: continuing at {snap.next}")
            return await app.ainvoke(None, config=config)
        if snap.values.get("stop_reason") not in RESUMABLE_STOPS:
            ctx.log(f"resume: run already finished ({snap.values.get('stop_reason') or 'complete'}); nothing to do")
            return snap.values
        async for past in app.aget_state_history(config):
            if past.next and not set(past.next) & {"finalize", "report"} and not past.values.get("stop_reason"):
                ctx.log(f"resume: rewinding past '{snap.values['stop_reason']}' stop to {past.next}")
                fork = {**config, "configurable": {**config["configurable"], **past.config["configurable"]}}
                return await app.ainvoke(None, config=fork)
        raise RuntimeError("no checkpoint to resume from")
