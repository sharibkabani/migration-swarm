# migration-swarm: architecture (Phase 0 proposal)

Status: proposal for review. Nothing here is built yet except the Docker sandbox runner
(`migration_swarm/core/sandbox.py`) and the benchmark verifier (`scripts/verify_benchmark.py`).

## 1. Shape

```mermaid
flowchart LR
  subgraph host["Host (engine only, no untrusted code runs here)"]
    CLI[CLI] --> G
    subgraph G["LangGraph run (SQLite checkpointer)"]
      A[analyze*] --> P[plan] --> S[setup*] --> L
      subgraph L["per layer, leaves first"]
        W["workers x N (parallel, 1 file each)"] --> J[judge*] --> R{accept?}
        R -- reject + exact errors --> W
        R -- "N fails" --> E[escalate to stronger model] --> J
        E -- still failing --> D[degraded fallback]
        ST[shared-types steward] -. between layers .-> W
      end
      L --> F[finalize*] --> REP[report.json / report.md]
    end
    B[budget + cost meter] --- G
  end
  subgraph dock["Docker sandbox (repo workdir only, network off except installs)"]
    T[tsc / tests / dependency-cruiser / cheat detector]
  end
  A & S & J & F -->|commands| T
```

`*` = pack-provided (`migration_swarm/migrations/js_to_ts/`). Everything else lives in
`migration_swarm/core/` and makes no TypeScript assumptions.

Layout:

```
migration_swarm/
  core/        sandbox, planner (toposort + SCC), graph wiring, retry/escalation, budget,
               cost meter, checkpointing, report, eval harness, CLI
  migrations/
    js_to_ts/  analyzer (dependency-cruiser), setup, prompts, judge checks,
               cheat detector (TS compiler API, runs in Docker), finalize, ts-migrate baseline
benchmarks/js_to_ts/manifest.yaml (+ verification.json)
```

The core talks to the pack through plain functions. No registry, base classes or plugin loader
until Phase 5 shows what two packs share. `--migration js-to-ts` is a lookup in a dict with one entry.

## 2. Your design, kept as-is

Analyze, plan, setup, per-layer parallel workers with file ownership, a single steward,
a deterministic judge, retry with exact errors, escalation, degraded fallback, finalize,
hard USD budget, SQLite checkpointing, LangSmith tagging, and a generic `escapes: dict[str, int]`
that the core never interprets beyond "sum, compare to budget, report per kLOC".

## 3. What I'd change or pin down, and why

### 3.1 Tests run against a "shadow build", not against `.ts` through a loader (biggest change)

Problem: test files are read-only, and they import source by path (`marked`'s specs do
`import '../../src/marked.js'`; hexo's tests `require('../../lib/hexo')`). To run them against
`.ts` sources you'd need a runtime TS loader (tsx, ts-node, ts-jest) wired into each runner's
config, and those loaders all have gaps: esbuild/tsx and Node's type stripping don't support
`export =` / `import x = require()`, ts-node's ESM loader is unreliable on new Node, and wiring
a jest transform means editing test config.

Proposal: after each layer the judge runs `tsc` (with `allowJs`) to emit JS into a **shadow tree**,
a copy of the repo where every source file (migrated `.ts` or still-`.js`) is replaced by
tsc's emitted `.js` at the **same path**. Tests, fixtures and configs are copied in byte for byte
and run there with the repo's own, unchanged test command.

- No test config edits, no loader, every TS syntax works, and the tests exercise exactly what
  tsc emits (what will ship).
- **Setup gate (deterministic):** before any LLM call, emit the *untouched* JS through tsc into the
  shadow tree and run the suite. It must match the baseline pass count. If it doesn't, setup
  adjusts `target` / `module` / `useDefineForClassFields` and the like, and if it still can't
  match, the repo is reported as "setup failed" without spending anything.
- Module shape is preserved: CJS repos stay CommonJS (`module: commonjs`, and exports keep
  their runtime shape, e.g. `module.exports = fn` becomes `export = fn`, not `export default`);
  ESM repos use `module: nodenext`. Import specifiers keep their spelling (`./foo.js` resolves
  to `foo.ts`). File paths never change except the extension.

### 3.2 Test-failure attribution by bisection

tsc errors carry a file name. Leaves-first ordering means the dependencies of a layer-k file are
already-accepted TS, so new errors in a layer are attributable to that layer's own files.
Test failures carry no file name, so when the suite regresses after a layer the judge
**bisects**: it swaps halves of the layer back to their original emitted JS until it isolates
the culprit files (about k·log2(n) suite runs for k culprits). On jest repos it first narrows the
candidates with `--findRelatedTests`. The bisection cap is configurable; if it's hit, the whole
layer is rejected with the failing test names.

### 3.3 Emitted-JS drift as a cheat signal (addition)

Type annotations erase. So for each migrated file the judge compares tsc's emitted JS against the
emit of the original JS (both normalized through the TS printer with comments stripped). Any
difference is a runtime change. It's reported as an escape count (`runtime_changed_statements`)
with a default budget of 0 and a per-file allowance for narrowing guards. This catches the
"delete the code the compiler complains about" cheat even when tests are weak.

### 3.4 Steward contract

- The steward owns one new file per repo (e.g. `src/__shared_types__.ts`). It must be
  **type-only**: the judge checks that its emit is empty, so it can't change runtime.
- Workers reply with the file plus an optional list of `shared_type_requests`
  `{name, definition, used_by, reason}`. They may use a local placeholder in the meantime.
  Between layers the steward merges or dedupes the requests, then the next layer's workers
  receive the shared file and import it with `import type`.
- If a steward change breaks already-accepted files (whole-project tsc), the steward retries.
  Accepted files are never re-opened silently.

### 3.5 Degraded fallback, defined precisely

1. Haiku worker: up to N retries (default 2) with the exact tsc errors, failing test names and
   escape-budget violations.
2. Sonnet escalation: same contract, one more attempt.
3. Degraded: Sonnet again, with the escape budget for explicit `any` lifted (still no
   `@ts-ignore` / `@ts-nocheck`). The file is accepted as **degraded** and its escapes are counted.
4. If that still fails tsc or tests, the file stays `.js`, `allowJs` stays on at finalize, and the
   report says exactly which files and why. Never silent.

### 3.6 Model calls

- Workers return the file in a fenced ```ts block plus a fenced ```json block for steward
  requests. That's plain text, with no tool calling and no structured-output dependency. (On
  Sonnet 5.5 a forced `tool_choice` returns a 400, so plain text also avoids the most common
  LangChain structured-output path breaking.)
- Prompt caching: the system prompt and the dependency type context go first and get cached,
  and the file under migration goes last.
- **Cost = API-reported usage (input, output, cache read/write tokens) × the price table in
  `config.yaml`.** The API returns tokens, not dollars, so that's the "real" number. Prices:
  Haiku 5.5 $0.10/$0.50 per MTok (≤100K-token prompts, $0.50/$2.50 above that); Sonnet 5.5
  $2/$10. The meter checks the budget **before** each call against a worst-case estimate for
  that call, so a run can't overshoot the hard cap by more than one call's worst case.

### 3.7 Pinned toolchain (one Docker "tools" image per pack)

- TypeScript **6.0.3** for tsc, the cheat detector and the ground-truth comparison. TS 7.0.2 is
  now npm `latest`, but its JS compiler API exists only under `typescript/unstable/*`. 6.0.3 is
  the last release with the stable API. Using one version for every system keeps the
  comparison fair. TS 7's `tsc` could later be a faster judge behind a parity check.
- dependency-cruiser **18.9.0** for analyze. I prefer it over madge (8.0.0, last release
  2024-08): it's maintained, handles mixed CJS/ESM, has JSON output and reports cycles.
- ts-migrate **0.1.35** for the codemod baseline. Its last release was 2022-11, so expect it to
  pin an old TS internally. It's run as-is and judged by our TS 6.0.3, and the report notes that.

### 3.8 Safety: the Claude Code baselines need a sandbox too (decision for you)

The swarm's LLM workers never execute anything. All execution goes through the Docker judge.
The two Claude Code baselines (`claude -p`, and subagents in worktrees) are different: to be
competent they **run tsc and the tests themselves**. Running them on the host would execute
untrusted repo code next to your home dir. Proposal: run Claude Code **inside a container**
whose only egress is an allowlist proxy (api.anthropic.com, plus the npm registry during the
install phase), using a **separate API key with a low workspace spend limit**, because
untrusted test code in that container could read the key. Section 6 asks you about this.

### 3.9 Benchmark hygiene

- Installs run with network into a writable mount. Tests always run with `--network none`, with the
  workdir mounted **read-only**, on a throwaway copy inside the container. Nothing a test suite
  writes reaches the host. This also fixed a real race: hexo has an un-awaited `unlink` that
  fails on Docker Desktop's slow bind mounts and passes on the container filesystem. Each baseline
  suite runs 3 times and must give identical counts to count as stable.
- Tests that need the network or are flaky are excluded **by command-line filter, never by
  editing files**, and listed under `excluded_tests` in the manifest. There are currently 2,
  both in stylelint.
- hexo has no lockfile upstream, so it installs with `npm install --before=<commit date>`, which
  makes resolution reproducible.
- Ground truth is used **only for type-signature comparison**. Some human migrations also
  refactored code or changed tests in the same commit, so their tests aren't reused.
- Ground-truth comparison (defined fully in Phase 2): emit `.d.ts` for both versions and, per
  exported symbol present in both, check *identical* (the `Equals<X, Y>` conditional-type trick)
  and *mutually assignable*, within one TS program. `any`-typed symbols on our side count as
  non-matches. Coverage (the share of GT symbols that exist on our side) is reported separately.

### 3.10 Smaller things

- Per-layer cost: hexo has deep chains of small files, so each layer runs tsc (incremental, cheap)
  plus a test run. If test time dominates, consecutive *small* layers are batched into one judged
  wave, which stays leaves-first and is still bisectable. I'll measure this before tuning it.
- The judge runs in one long-lived container per run (`docker exec`) rather than one container
  per command, so tsc's incremental state stays warm. The container is still network-off.
- The package download cache is a Docker volume (`msw-pkg-cache`) shared between repos and never
  mounted on the host. npm and yarn verify lockfile integrity hashes, so poisoning risk is low.
  It can be split per repo if you'd rather.

## 4. What stays pack-specific (JS->TS)

Analyzer (dependency-cruiser invocation and JSON-to-graph), tsconfig/setup rules, the shadow-build
judge, the cheat detector and its escape keys (`explicit_any`, `implicit_any`, `ts_ignore`,
`ts_expect_error`, `ts_nocheck`, `as_unknown_as`, `non_null_assertion`, `as_cast`,
`runtime_changed_statements`), the test-file hashing rules (`.ts` renames may only add types),
prompts, finalize, ts-migrate baseline, ground-truth type comparison.

## 5. Benchmark (verified)

`benchmarks/js_to_ts/manifest.yaml`, verified by `scripts/verify_benchmark.py` into
`benchmarks/js_to_ts/verification.json` (2026-11-27). Source LOC are cloc JavaScript code lines
in the source dirs, excluding tests.

| repo | source LOC | files | module | runner | ground truth | tests passing (skipped) | stable runs |
|---|---:|---:|---|---|---|---:|---|
| cheerio | 1,539 | 13 | CJS | jest | `726f94a` (moved lib/ to src/) | 693 (0) | 3/3 |
| yup | 1,895 | 26 | ESM (babel) | jest | `b97c39d` (24/26 files) | 572 (2) | 3/3 |
| marked | 2,349 | 12 | ESM (native) | jasmine | `cb54906` | 1,629 (0) | 3/3 |
| hexo | 6,312 | 144 | CJS | mocha | `148ed7c` | 1,147 (5) | 3/3 |
| knex | 18,493 | 146 | CJS | mocha (unit) | none | 1,849 (50) | 3/3 |
| stylelint | 25,297 | 393 | CJS | jest | none | 14,187 (13) | 3/3 (+5/5 earlier) |
| mathjs | 37,607 | 676 | ESM (native) | mocha | none | 6,717 (21) | 3/3 |

Considered and not used: socket.io (992 LOC), uuid (734), cron (754) and htmlparser2 (1,428),
which were too small to exercise a swarm; express-validator, whose "migration" was a rewrite; and
redux and helmet, where no clean JS-to-TS commit was found in history.

## 6. Decisions (approved 2026-11-27)

1. Shadow-build judging (3.1): **yes**, tests run against tsc's emitted JS at the original paths.
2. Claude Code baselines (3.8): **locked-down container**, egress limited to the Anthropic API,
   with a separate spend-limited key.
3. Emitted-JS drift (3.3): **rejecting** escape type, default budget 0.

## 6. Running on a Claude plan instead of a billed key (`--backend plan`)

Added 2026-11-27 so the benchmark can run on a Pro plan.
Per https://support.claude.com/en/articles/15036540, `claude -p` and the Claude Agent SDK draw
from plan limits when signed in with a plan. Direct Messages API calls are not covered.

- **Swarm:** each model call becomes one Claude Agent SDK turn (`core/plan_llm.py`):
  - no tools, no settings or CLAUDE.md, our own system prompt, no session persistence, an empty cwd;
  - `ANTHROPIC_API_KEY` is removed from the process so nothing silently bills;
  - Claude Code adds about 670 tokens per call, cached for 1h;
  - the reported usage is priced with the same table, so `$` columns are API-equivalent and the
    budget still applies.
- **Claude Code baselines:** they use `CLAUDE_CODE_OAUTH_TOKEN` and drop `--bare`, because bare
  mode never reads OAuth. Output is stream-json so rate-limit events are visible.
- **Usage limits:**
  - The swarm pauses all calls until the window resets (shared pause), for at most
    `plan.max_wait_s` in total, then stops as `plan_limit`; `resume` continues the run.
  - A baseline that hits the limit is resumed in the same session (`--resume`) after the reset,
    with the remaining budget.
  - Waiting time is excluded from wall time and reported as `plan_limit_wait_s`.
- **Caveats:**
  - Plan throttling still affects timing between waits, so wall time and parallel speedup are
    noisier than on the API.
  - No LangSmith tracing on this path.
  - Runs share the plan's limits with your own interactive Claude use.

## 7. Interactive mode and providers (added 2026-11-27)

- **Install:** `uv tool install git+…` or `pip install`. Running `migration-swarm` with no
  command starts `migration_swarm/tui.py` (Rich + questionary).
- **Flow:** provider → auth → repo → free-text request → plan screen → live dashboard → summary.
- **Request routing:** `core/intent.py` asks the planner model only to *route* the request to a
  supported pack and extract options (source dirs, budget). Unsupported requests are refused with
  the reason. Everything after routing is the pack's deterministic pipeline.
- **Plan approval:**
  - The graph is compiled with `interrupt_before=["setup"]`. The run analyzes and plans, then
    pauses with nothing spent; it continues only on approval.
  - A declined run can still be resumed later with `resume`.
- **Live view:** `core/events.py`. Nodes and the LLM layer emit events (phase, layer, agent
  start/progress/done, judge steps, test runs, verdicts, steward, plan waits). Streaming output
  feeds `agent_progress`. Events go to listeners and to `runs/<id>/events.jsonl`, except
  progress events.
- **Providers:** `core/providers.py`, with model ids `anthropic:` / `google_genai:` / `openai:`.
  `config.provider` picks a profile from `provider_models`, and explicit `models` entries win.
  Prompt caching markers are only sent to Anthropic.
- **Unverified:** Gemini and OpenAI are wired and construct correctly but haven't been run on a
  benchmark yet.

## 8. Phase 3: MCP server, skill, Claude Code plugin (added 2026-11-27)

- **`migration_swarm/mcp_server.py`** (MCP Python SDK 2.x `MCPServer`, stdio, `migration-swarm mcp`).
  Tools: `list_migrations`, `start_migration`, `get_status`, `approve_plan`, `get_report`, `cancel`
  and `list_runs`.
  - Runs are detached `migration-swarm run` processes, so tool calls return immediately and the
    client polls.
  - `start_migration(review_plan=true)` runs `--plan-only`: analyze, plan, write
    `plan_summary.json`, stop at `awaiting_approval` with nothing spent. `approve_plan` then runs
    `migration-swarm approve`, which resumes from the checkpoint before setup.
  - Claude auth `auto` uses the Claude plan login when signed in.
- **`skills/migration-swarm/SKILL.md`** sets the workflow, including that Claude must show the plan
  and never approve it on the user's behalf.
- **Plugin:** `.claude-plugin/plugin.json` declares the MCP server inline. A root `.mcp.json` would
  also load as a project MCP server in plain checkouts of this repo. `.claude-plugin/marketplace.json`
  (marketplace `migration-swarm-tools`, source `./`) makes the repo installable.
  - The server runs with `uv run --frozen --project ${CLAUDE_PLUGIN_ROOT}`. Its environment lives in
    `${CLAUDE_PLUGIN_DATA}/venv` and runs in `~/.migration-swarm/runs`, so both survive plugin updates.
  - `claude plugin validate .` passes.
- **Verified:** a stdio MCP client drove plan → approve → status → report on a fixture repo (Claude
  plan backend, 24 s). The plugin's exact launch command initializes in 6.4 s cold and 1.3 s warm.
- **Not verified:** installing through `/plugin install` inside an interactive Claude Code session
  (it needs a human session).

## 9. Per-unit ladders (speed, 2026-11-27)

- **Before:** each retry round waited for every unit in the layer. In an aborted cheerio run,
  43 of 44.5 minutes were spent waiting on the slowest unit of each round.
- **Now:** a worker task runs its unit's whole ladder (write → judge → retry → escalate). Judging
  is serialized under one lock, because it edits the shared clone, and runs on that one candidate
  plus everything already accepted. Layers and the steward between layers are unchanged.
- **Output cap:** raised to `16000 + 3 × chars/3`, so adaptive thinking fits. A cut-off reply is a
  paid call thrown away.
- **Trade-offs:**
  - More, smaller test runs. Each is about 6–10 s on cheerio and overlaps with other units' model
    calls.
  - A crash while a unit is mid-attempt redoes that attempt on resume. Spend is persisted after
    every call, so the budget stays exact.

## 10. Dependency-driven scheduling (2026-11-27)

- **Graph:** `analyze → plan → setup → migrate → finalize → report`.
- **Scheduling:** `migrate` is one async scheduler. Each unit waits only for the units it imports,
  not for a whole layer, then runs its ladder; at most `concurrency` units run at once. Layers
  remain only as import depth (shown in the plan; also used for the judge's log labels).
- **Steward:** a unit's shared-type requests are merged right after it is accepted, serialized,
  and before anything that imports it starts.
- **Resume:** unit progress is saved to `units.json` after every verdict. Resume re-enters
  `migrate`, skips finished units and keeps pending units' attempts. An attempt that was in flight
  is redone.
- **Test:** `tests/test_scheduler.py` makes the `a↔b` cycle slow and checks that `format.js`,
  which only imports `constants.js`, starts before the cycle is resolved. Under layers it couldn't
  have.

## 11. Compiler-assisted drafts and retry measurements

During setup the JS→TS pack runs TypeScript's infer-from-usage code fix in the read-only,
network-disabled tools container. Each source file is viewed as TypeScript in memory, with the
rest of the project at its original revision. The pass keeps standalone annotation insertions
that contain no explicit `any`, parse successfully together and reduce the file's semantic
diagnostic count. Workers receive the draft and up to 30 remaining diagnostics when every file
in their unit has a useful draft. The normal judge checks the worker's candidate against the
current dependency tree. Set `js_to_ts.infer_from_usage: false` to benchmark retries alone.

When a response is truncated or unusable, the next worker sees the most recent usable draft,
its rejection reasons and subsequent delivery failures. In `events.jsonl`, worker
`agent_done.output_by_file` records how each file was returned, and `unit_start` records the
last dependency to finish, dependency wait and worker-slot wait for this scheduling session.
The report ranks units by cumulative model-call time. These times overlap across workers.

## 12. Optimistic scheduling, repairs, and the up-front contract (2026-11-29)

These are core mechanisms, usable by any migration pack.

- **Optimistic scheduling** (`schedule: optimistic`, default). Every unit starts at once against its imports'
  *current* interfaces (for js-to-ts: declarations TypeScript infers from the original JS) instead of waiting for
  them. When an acceptance breaks units accepted earlier, the pack's verdict lists them under `collateral`
  (`{source path: {reasons, files}}`). The core reopens each one with those errors and its accepted text to edit.
  A unit that has used up its ladder gets up to `max_repairs` escalation attempts. `schedule: deps` restores
  waiting for imports. On cheerio this cut wall time from ~1,200 s to 684 s.
- **Contract step** (optional pack hooks `contract_prompt(ctx, setup)` and `apply_contract(ctx, setup, text)`).
  It runs between setup and migrate. The steward model designs the cross-unit contract once, so cheap parallel
  workers agree on shared types. This is the skeleton-first idea from C→Rust work (EvoC2Rust, ORBIT). js-to-ts
  writes the shared types file from every module's inferred declarations, the npm packages' type names, and the
  repo's shipped `.d.ts`. A rejected contract is retried once; if it is rejected again, workers start without it.
- **Prompt caching across retries.** A pack's `worker_prompt` may return the user prompt as `[stable, rest]`.
  The stable prefix gets a cache breakpoint, so retries on the same model reuse it.
- **Residue fixer** (`core/fixer.py`, optional pack hook `fixer`). Units still failed after the swarm go to one
  tool-using agent on the strong model, built with LangChain `create_agent`, so it works with any provider. The
  loop runs on the host, so keys never enter a container. The pack gives it narrow tools: js-to-ts provides
  `read_file`, `write_file`/`edit_file` (assigned files only, kept in memory) and `check` (the judge's static
  checks in Docker). It starts from the workers' last drafts and their rejection reasons. Its drafts are judged
  like any candidate, tests included. Spend is metered and capped by `fixer.max_usd`; steps by `fixer.max_steps`.
  Anthropic prompt caching covers the growing conversation.

## 13. Cheap workers for the bulk, one agent for the tail (2026-11-30)

Pilot data (cheerio, yup) showed where the money went. Haiku workers handled most files for about $0.20 per
repo. One-shot Sonnet escalations cost $1.1–1.4 per run, and on yup most of their replies were unusable. The
first tail agent could only edit its assigned files, but the real errors were mismatches with files already
accepted.

Design, core only:
- **Workers only.** When the pack has a `fixer` hook and the backend is `api`, the ladder stops after the worker
  rungs (`ladder(..., escalate=False)`). Set `fixer.escalate_first: true` to keep the old escalations. Without a
  tail agent (e.g. the plan backend) the escalation rungs come back.
- **One tail agent for everything the workers could not finish.** It may also edit any accepted unit. js-to-ts
  tools read by line range (≤300 lines), edit snippets exactly (with a whitespace-insensitive line fallback), and
  `check()` runs the judge's static checks on every changed unit plus errors elsewhere.
- **All or nothing.** Every unit the agent changed is judged together, tests included. If a previously accepted
  unit fails, all its changes are reset (`git reset --hard` to before the agent's round) and only the residue
  units are judged. The agent cannot make the result worse than the workers left it.
- **Agent ladder** (`fixer.agents: [worker, escalation]`). The tail goes first to an agent on the cheap model
  (cap `fixer.max_usd.worker`, default $0.40), then what is still failed to one on the strong model, starting from
  the cheap agent's drafts. Agent steps run at `fixer.effort: low`. On yup, Sonnet's thinking output was ~60% of
  the agent's $1.41, while cache reads were ~15%. The agent's first message carries a `check()` result, so it skips
  a round trip.
  Measured on yup: the Haiku agent ($0.05, 14 calls) fixed none of the 3 leftovers and added ~4 minutes, so the
  default is now `fixer.agents: [escalation]`.

## 14. Triage, and the current pipeline (2026-12-01)

```
analyze → plan → setup → contract → triage → migrate (cheap workers, batch judge) → tail agent → finalize → report
```

- **Triage** (optional pack hook `triage_context`). One strong-model call reads a compact view of every unit and
  returns JSON: global guidance (libraries and existing types to use, conventions, pitfalls), plus, per unit,
  `hard` and notes. Hard units (at most `triage.max_hard_share`, 15% by default) get one cheap attempt with the
  brief, then go to the tail agent. Without a tail agent they get two strong-model attempts instead. They are
  scheduled first. The triage view includes the judge's rules, and the triage model must not suggest anything
  they forbid.

  We first tried one strong-model attempt for hard units, and a free replay on the Claude plan showed why that is
  wrong. On yup, Sonnet one-shots failed on all three hard files and cost $2.28 at API prices: `mixed.js` alone
  wrote 125k output tokens over 790 s and was cut off. The same replay caught the brief suggesting
  `as unknown as`, which the judge forbids. The guidance is prepended to the cached part of every worker prompt and to the tail
  agent's task. The js-to-ts view lists, for each unit: size, how many files import it, patterns found (prototype
  classes, `this instanceof` guards, dynamic property writes, `arguments`), and the inferred declarations. On
  yup it ranks `mixed.js` (498 lines, imported by 7 files) first, and flags `object`, `array` and `string`, the
  files that failed every pilot run.
- **Batch judge.** Candidates that queue while the judge is busy are judged in one round. On yup this cut the
  migrate phase from 723 s to 336 s.
- **Tail agent tools return the check result after every edit,** so one model step covers a fix and its
  verification.
- **Shared files repair.** When an acceptance breaks a file that belongs to no unit (the shared types), the
  steward repairs it (capped by `max_shared_repairs`).
- **Large drafts are edited, never rewritten** (js-to-ts: drafts over 200 lines; whole-file rewrites were cut off).

## 15. Writing a migration pack

The core is migration-agnostic. A pack is a module in `migration_swarm/migrations/<name>/` exposing:

| hook | required | what it does |
|---|:---:|---|
| `NAME`, `DESCRIPTION`, `INTENT_HINT` | ✓ | identity; the description is also shown to the triage model |
| `detect_repo_spec(repo, source_dirs)` | ✓ | how to install and test the repo (image, commands, protected test paths) |
| `analyze(ctx)` | ✓ | `{files, edges, loc, total_loc, cycles}`: the units and their dependency graph |
| `setup(ctx)` | ✓ | toolchain, baseline test run, anything the judge needs; returns `setup_info` |
| `worker_prompt(ctx, setup, files, retry, degraded)` | ✓ | `(system, user)` or `(system, [stable, rest])`; the stable part is cached |
| `parse_worker_output(text, files, previous, outcomes=)` | ✓ | reply → `(files, shared_requests, problems)` |
| `judge(ctx, setup, unit_files, candidates, accepted, layer)` | ✓ | verdicts per unit: `accepted`, `reasons`, `escapes`, optional `collateral` (other files the candidates broke, keyed by unit file or shared path) |
| `finalize(ctx, setup)` | ✓ | whole-project check, commit to the branch |
| `ESCAPE_KEYS` | ✓ | names of the escape counts the judge reports (e.g. `any`, casts) |
| `steward_prompt`, `apply_steward` | – | the shared-contract file workers request types for |
| `contract_prompt`, `apply_contract` | – | strong model designs the shared contract up front |
| `triage_context(ctx, setup, unit_files)` | – | compact text view of every unit for triage |
| `fixer(ctx, setup, unit_files, residue, units)` | – | tail-agent `(system, task, tools, collect)`: narrow tools (read, edit in memory, check) |
| `report_final(final)` | – | lines for the report's "Final checks" section (default: the `finalize` result's scalar fields) |
| `config_task(ctx, analysis)`, `config_check(ctx)` | – | config/dependency/infra work for the config agent: `{goal, files (globs), notes}`, and its check ("" = fine) |
| `contract_text(ctx, setup)` | – | the current contract, shown to the re-plan step so it can revise it |
| `eval_prepare`, `eval_score`, `eval_flatten`, `EVAL_TABLE`, `BASELINES` | – | benchmark harness |

Everything else is in the core and applies to every pack: scheduling (optimistic, reopen and repair), per-unit
ladders, batch judging, triage routing and guidance, tail agents with all-or-nothing acceptance, budget metering,
prompt caching, checkpointed resume, events and the dashboard, the MCP server and plugin.

## 16. Plan backend agent, polish, plan limits (2026-12-02)

- **Tail agent on the Claude plan.** With `--backend plan`, the tail agent runs through the Claude Agent SDK.
  The pack's Python tools become in-process MCP tools (`plan_llm.plan_agent`), so plan runs get the full
  pipeline, unbilled.
- **Polish.** With budget left (`fixer.polish_max_usd`, default $0.50), the strong agent tightens degraded units
  to the strict escape budgets, one unit at a time in dependency order, with the fewest escapes first within
  each layer. A unit that fails is rolled
  back and stays degraded. Measured on cheerio (free, plan): both degraded files were tightened for $0.47,
  ending at 24 casts/kLOC and 0 `any`, against Claude Code's 23 and 0.
- **Degraded allowances.** These are unlimited by default and can be capped per file with a dict. On cheerio,
  caps of 2 `any`, 15 casts and 10 non-null assertions cost 2 files and doubled the cost, so the default stays
  unlimited and the polish pass does the tightening.
- **Plan limits.** Worker calls and the tail agent share `LLM.note_plan_limit`: every plan call pauses until the
  limit resets, and that time is excluded from wall time. Past `plan.max_wait_s` the run stops with
  `stop_reason: plan_limit`, which `resume` continues from. An agent that made no calls does not re-judge its
  inputs.
- **Judge.** Added export statements (`module.exports =`, `exports.x =`, `export`) are always rejected, whatever
  the added-token budget. An `export =` for a `declare`d name emitted `module.exports = parse;` for an undefined
  name and crashed every test on cheerio. The agent's `check()` also runs the tests once the static checks pass.
- **Note on plan runs.** They are unbilled but use the same 5-hour limit as the person's own Claude use. Three
  cheerio runs in one evening exhausted it.

## 17. Lead phase: hard units first (2026-12-03)

```
analyze → plan → setup → contract → triage → lead → migrate (cheap workers) → tail agent → polish → finalize → report
```

**Why.** Antigravity's swarm guidance says to swarm only work that "can proceed independently" and to split it
so pieces "don't collide"; tightly coupled work goes to a single strong agent
([docs](https://antigravity.google/docs/swarm/)). Our pilots showed the cost of ignoring that. On yup,
`mixed.js` (the base class every schema inherits from) stayed untyped until the tail agent at the end. Meanwhile
the workers converted `string`, `date` and `array` against its old JavaScript and failed, and typing `mixed.js`
afterwards broke files that had already been accepted.

**How** (`lead_node`, `fixer.lead_hard`, `fixer.lead_max_usd` default $1.00). After triage, the strong tail
agent converts only the hard units, with the judge's checks and tests in its loop, before any worker starts.
- An accepted hard unit is done. Its dependents are converted against its typed declarations, because the judge
  emits them and `deps_declarations` reads them.
- A hard unit the lead does not finish keeps its one cheap attempt, which starts from the agent's draft. Then the
  tail agent handles whatever is left.
- The lead's history entry is not an attempt, so the ladder is unchanged.

**Tests.** A mocked test checks the order (lead first, hard units never sent to workers when accepted) and the
fallback (one cheap attempt from the agent's draft). A Docker end-to-end test on the prototype fixture uses the
real judge and real tools. Triage marks `base.js` hard, the lead types it, and the worker converting `num.js`
receives `Base`'s typed declarations (`add(fn: Test): this;`). All files are accepted and the tests match the
baseline.

**Protected hubs (2026-12-03).** On the first lead run the lead converted all 3 hard yup units. Small files
accepted afterwards (`sortByKeyOrder`, `boolean`, `date`) then changed their exported types and broke them, and
the hubs were reopened and lost. Now the units triage marks hard are protected. A candidate whose acceptance
breaks one is rejected and reverted, with the hub's new errors as its reasons, so the small file adapts to the
hub, as the worker prompt already asks ("keep the exported API compatible"). Breaking any other unit still
reopens that unit.

## 18. Config agent and the re-plan loop (2026-12-05)

```
analyze → plan → [approval] → config → setup → contract → triage → lead → migrate → tail agent ─┐
                                                                     ↑                            │ failures left
                                                                     └──────── replan ←───────────┘ (bounded)
```

Both are core features, available to any pack. They follow the reference migration architecture (an orchestrator
with code, dependency and config agents, and a failure → re-plan loop) without giving up the deterministic judge.

- **Config agent** (`core/configure.py`, pack hooks `config_task(ctx, analysis)` and `config_check(ctx)`).
  Migrations often need changes outside the source units: dependencies, build and test config, infrastructure,
  env templates. The pack returns a goal plus the globs of files that may change. The strong agent edits only
  those files through core-owned tools (reading anywhere, writing only within the globs and inside the repo) and
  runs the pack's check. If the final check passes, the changes are committed; otherwise they are reverted. It
  runs after plan approval (the pause is now before `config`, the first step that spends) and before setup, so
  setup installs and baselines what it changed. Cap: `config_agent.max_usd`. js-to-ts needs none (setup does its
  config deterministically). A pack such as MongoDB → Postgres would use it for the driver dependencies, the
  database service in compose and test config, and env templates.
- **Re-plan loop** (`replan_node`, `replan.max_rounds` default 1, `replan.min_usd`). A local repair loop can fix a
  file but not a bad plan. When units still fail after the tail agent, the strong model sees each one's last
  errors, how often it was reopened, the current guidance, and the current contract (optional pack hook
  `contract_text`). It returns revised guidance, revised hard markings, and optionally a revised contract,
  applied through `apply_contract` and rejected if anything stops compiling. The failed units go back to the
  first rung and get a fresh round (cheap workers, then the tail agent), starting from their last drafts.
- **Shared agent runner** (`fixer.run_agent`). The tail agent, lead, polish and config agent share one loop:
  API or plan backend, tools run one at a time, a metered and capped spend, a per-step log, and plan-limit pauses.
