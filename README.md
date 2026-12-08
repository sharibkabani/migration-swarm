# migration-swarm

Migrate a codebase with a swarm of LLM agents checked by a deterministic judge. The engine is
migration-agnostic: each migration is a pack (analysis, prompts, judge, agent tools) on a shared core. The
first supported migration is **JavaScript → strict TypeScript** (`js-to-ts`).

![Live dashboard of a run: Haiku workers converting yup's files in parallel, with the judge's verdicts in the activity feed](docs/images/dashboard.webp)

*A run on [yup](https://github.com/jquense/yup) about 3.5 minutes in: 17 of 26 files done, $0.07 spent.*

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the technical design (section 15: writing a migration pack) and
[`docs/ROADBLOCKS.md`](docs/ROADBLOCKS.md) for the open problems, with evidence and approaches.

## Goals

- **Verifiable, zero-trust migrations.** Your repository is cloned into an isolated workspace and
  never modified in place. Dependency installation and test suites run inside Docker containers with
  networking disabled during tests, and test files are hashed and kept read-only.
- **Strict correctness enforced by a deterministic judge.** Every migrated file must pass:
  - zero errors under TypeScript `strict`;
  - no `any`, `@ts-ignore`, `@ts-expect-error`, or `@ts-nocheck`, and tight per-file budgets for
    casts (`as`) and non-null assertions (`!`);
  - AST-normalized emitted JavaScript matching the original JS (catching agents that delete or alter
    runtime logic to silence type errors);
  - the repo's unchanged test suite passing against a **shadow build** (`tsc`-emitted JS at the
    original paths, with bisection to attribute test regressions to specific files).
- **Cost- and latency-efficient parallelism.** Cheap worker models convert files concurrently (all at
  once against their imports' current interfaces, reopening a file when a later acceptance breaks it).
  The few files they cannot finish go to a tool-using tail agent on the strong model, which iterates with
  the judge's own checks. Cross-file types are coordinated through a shared contract,
  and hard USD spend caps come with checkpointed resume.
- **Reproducible, apples-to-apples benchmarking.** Evaluate the swarm alongside `ts-migrate` and
  single-agent/subagent baselines across real open-source repositories, comparing strict cleanliness,
  escape usage, runtime equivalence, cost, wall time, and declaration similarity against human
  ground-truth migrations.

## What's Been Done So Far

### Built & Working

- **Architecture & verified 7-repo benchmark (`benchmarks/js_to_ts/manifest.yaml`)** — Verified
  baseline test stability (3/3 identical runs) across `cheerio`, `yup`, `marked`, `hexo`, `knex`,
  `stylelint`, and `mathjs` (1,539 to 37,607 source LOC; CommonJS and ESM; Jest, Mocha, and
  Jasmine), with human ground-truth commits mapped for `cheerio`, `yup`, `marked`, and `hexo`.
- **Core swarm engine (`migration_swarm/core/`)** — LangGraph workflow with SQLite checkpointing
  (`analyze → plan → config → setup → contract → triage → lead → migrate → tail agent → replan ↺ → finalize → report`), Tarjan SCC cycle
  grouping, a **config agent** (dependency/config/infra changes a pack asks for, committed only if its check
  passes), a bounded **re-plan loop** (failures go back to the lead, which revises guidance, hard units and the
  contract), **triage** (one strong-model call marks the hard units and writes guidance every worker gets), a
  **lead** phase (the strong agent converts the hard units first, so the rest are typed against them), optimistic scheduling (every unit starts at once; a unit broken by a
  later acceptance is reopened), batch judging (merge-queue style), per-unit write/judge/retry ladders on the cheap model, an up-front shared contract designed
  by the strong model, and **tail agents**: host-side tool-using agents (LangChain `create_agent`, any
  provider) on the strong model, optionally preceded by a cheap one. It finishes the units the workers
  could not and may adjust accepted units. Its changes are judged as one set and rolled back entirely if
  anything regresses. A polish pass then tightens degraded files within a small cap. On a Claude plan login
  the agent runs through the Agent SDK and pauses through plan limits. Also: prompt caching across retries,
  hard USD budget metering, raw-reply logs, and
  `status` / `watch` / `cancel` / `resume` support.
- **JS → TS migration pack (`migration_swarm/migrations/js_to_ts/`)** — `dependency-cruiser`
  analysis, deterministic baseline setup gate, pinned TypeScript 6.0.3 Docker tools image, shadow-build
  test runner with failure bisection, AST cheat detector and emitted-JS drift checker, shared-types
  steward, npm export inspection, filtered `infer-from-usage` draft seeding, and `SEARCH`/`REPLACE`
  edit-based retries.
- **Evaluation harness & baselines (`migration-swarm eval`)** — Uniform scoring across systems into
  `results.md` / `results.csv` / `runs.csv`, TypeScript `.d.ts` ground-truth comparison
  (`tools/node/gtcompare.mjs`), `ts-migrate` baseline, and containerized Claude Code baselines.
- **Interactive TUI, providers, & Claude Code integration** — Rich/questionary interactive wizard
  with natural-language request routing and pre-spend plan approval, `--backend plan` support for
  Claude Pro/Max plan logins (with rate-limit pause/resume), multi-provider wiring (Claude, Gemini, OpenRouter,
  OpenAI — Gemini and OpenAI are wired but not yet benchmarked), `uv`/`pip` packaging, stdio MCP
  server (`migration-swarm mcp`), and Claude Code plugin/skill (`.claude-plugin/`).
- **Test coverage** — 390 non-Docker tests, most of them 329 real model replies replayed through the parser
  (built from saved runs), plus 500 randomized edit cases, real emitted-JS pairs for the judge, and unit tests
  of scheduling, triage, tail agents, budgets, resume, the TUI and the MCP server. 13 Docker tests run the
  real judge end to end, including a fixture with old-style prototype classes.

### Pilot Results (Cheerio & Yup)

One run per cell so far, on the two smallest benchmark repos, so treat the differences as rough. Every run
is in `evals/js-to-ts/`. "Success" means every file migrated, zero strict errors, tests equal to baseline,
and no protected-test changes.

| System | Repo | Success | Migrated | Strict errors | Tests | `any` /kLOC | `as` /kLOC | GT equiv | Cost | Wall time |
|---|---|:---:|---:|---:|---|---:|---:|---:|---:|---:|
| `ts-migrate` (3 runs) | cheerio | ✗ | 13/13 | 40.3 ± 3.5 | 693/693 | 183 | – | 0% | $0.00 | 6 s |
| Claude Code single agent (Sonnet 5.5) | cheerio | ✓ | 13/13 | 0 | 693/693 | 0 | 23.4 | **31%** | $2.87 | 21m 08s |
| **Swarm** (`2026-11-30-swarm-fixer`) | cheerio | ✓ | 13/13 | 0 | 693/693 | 4.5 | 42.2 | 7% | **$1.58** | **12m 12s** |
| `ts-migrate` (3 runs) | yup | ✗ | 26/26 | 9.0 | 572/572 | 160 | – | 1% | $0.00 | 9 s |
| Claude Code single agent (Sonnet 5.5) | yup | ✓ | 26/26 | 0 | 572/572 | 0 | 29.6 | 4% | **$1.56** | **15m 21s** |
| **Swarm** (`2026-12-01-yup-v7`, triage) | yup | ✓ | 26/26 | 0 | 572/572 | 9.5 | 35.9 | 5% | $1.88\* | **10m 26s** |

\* The yup run was interrupted when the controlling Claude Code session ended, partway into the tail agent,
and was resumed from its checkpoint. About $0.44 of agent spend was lost in the restart, so an uninterrupted run
would have cost about $1.44. The wall time excludes the gap.

Against a single Claude Code agent, the swarm is 45% cheaper and 42% faster on cheerio. On yup it is 32% faster
and about the same cost: about 8% cheaper if the lost spend is excluded, 20% dearer if it is counted. Both
systems pass every check. On yup, triage marked exactly the 3 files the cheap workers then failed
(`mixed`, `object`, `array`), and every unmarked file passed. Both systems pass every check. Where the swarm is weaker is type quality: it uses more casts, keeps a
few `any` in degraded files (the last worker try may exceed the escape budgets), and matches the
maintainers' types less often on cheerio (7% vs 31%).

How we got here, measured on these repos:

| Change | Effect |
|---|---|
| Edit-based retries (SEARCH/REPLACE) | cheerio `any` 231 → 3; cost $1.53 → $1.16 |
| Optimistic scheduling (no waiting for imports) | cheerio wall time ~1,200 s → 684 s |
| Reopen/repair units broken by later acceptances | no leftover strict errors from late interface changes |
| Tail agent instead of one-shot Sonnet escalations | yup from 25/26 files and $2.63 → full success at $1.64 |
| Serialized agent tools; drafts judged even after an agent error | fixed a crash that lost an agent's $0.80 of work |
| Batch judging (merge queue) | yup Haiku-and-judge phase 723 s → 336 s |
| Triage (Sonnet lead marks hard units, briefs every worker) | yup: the 3 marked files were exactly the 3 the workers failed; Haiku phase 229 s |
| Hard units: one cheap try, then the tail agent (not Sonnet one-shots) | free replay: Sonnet one-shots on yup's hard files all failed and would have cost $2.28 |
| Cheap-model agent before the strong one; low effort for agent steps | yup $1.64 → $1.35, but 1,030 s → 1,285 s: the Haiku agent ($0.05) fixed none of the 3 leftovers, so it only added time |

Also measured: a single interactive Codex session (`2026-11-27-codex`, unmetered) migrated cheerio in
5m 20s with 34% GT equivalence. It is not a comparable controlled run.

### What's Next

- Rerun cheerio on the current pipeline. Its numbers above are from before triage and the tail agent redesign.
- The tail agent is now most of the cost ($1.19 for 3 files on yup). It also leaves the degraded files with a few
  `any`: let it tighten them when it has budget left.
- Cut tail-agent cost and time further. On yup the Sonnet tail agent is still $1.12 of $1.35 and most of the
  wall time. The Haiku agent fixed nothing there, so it is now off by default
  (`fixer.agents: [worker, escalation]` turns it back on); not yet re-measured.
- Raise type quality (fewer casts and degraded files, closer to ground truth) without losing the cost lead.
- Run the full multi-repo benchmark (3 runs per cell, all systems) once the pilots hold up.
- Validate Gemini and OpenAI providers on real runs, and add migration packs beyond `js-to-ts`
  (the core's hooks are generic: contract, worker prompts, judge, tail-agent tools).

## Install

You need Python ≥ 3.12 and **Docker**. Your repo's install and test commands run inside
containers, never on your machine.

```bash
uv tool install git+https://github.com/sharibkabani/migration-swarm
# or
pip install git+https://github.com/sharibkabani/migration-swarm
```

## Use

```bash
cd your-js-repo
migration-swarm   # or `msw`
```

The interactive mode walks you through four steps:

1. **Provider.** Pick Claude, Gemini or OpenAI. With Claude you can use your Claude plan login
   (Pro/Max) instead of an API key; usage then counts against your plan's limits and isn't billed.
2. **Request.** Describe the migration in your own words, e.g. "convert lib/ to strict TypeScript".
   It is matched to a supported migration, or you get told it isn't supported.
3. **Plan.** Review the plan before anything is spent: files and import-graph layers, the model
   for each role, the budget and a cost estimate, and how the result is judged. Approve it, change
   the budget, or cancel.
4. **Run.** Watch the agents live. Each file gets a cheap worker, retried with the judge's exact
   errors. Files the workers cannot finish go to tail agents that fix them with the judge's own checks.

The result is a branch in a local clone, plus a report. Your repo is never modified, and nothing
is pushed.

### Web dashboard

```bash
migration-swarm web            # opens http://127.0.0.1:8765 (or the next free port)
migration-swarm web <run-id>   # open a specific run
```

A live view of every run (CLI, eval or MCP): the pipeline's progress, files by status, spend, the agents working
right now with their latest output, the lead's brief, an activity feed, and each file's full attempt history.
Click an agent (running or recently finished) to watch its live transcript: a worker's reply as it streams, or a
tool agent's steps (its text, each tool call with arguments, each result). It binds to 127.0.0.1 only and is read-only.

### From Claude Code (plugin: MCP server + skill)

```
/plugin marketplace add sharibkabani/migration-swarm
/plugin install migration-swarm@migration-swarm-tools
```

Then ask Claude something like "migrate this repo to TypeScript with migration-swarm". The skill has
Claude follow a fixed sequence:

1. Plan the run in the background. Nothing is spent at this step.
2. Show you the plan and wait for your approval.
3. Start the run and report progress as it goes.
4. Summarize the report at the end.

MCP tools: `list_migrations`, `start_migration`, `get_status`, `approve_plan`, `get_report`,
`cancel` and `list_runs`. The plugin needs [`uv`](https://docs.astral.sh/uv/). On first start it
installs its own environment into the plugin's data directory, which takes a few seconds. If that
first start is slow on your network, launch Claude with `MCP_TIMEOUT=120000`.

The server can also run without the plugin: `migration-swarm mcp` (stdio).

### Non-interactive

```bash
migration-swarm run ./repo -m js-to-ts --provider gemini --budget 3
migration-swarm run ./repo -m js-to-ts --backend plan        # Claude plan login
migration-swarm watch <run-id>
migration-swarm status <run-id>
migration-swarm resume <run-id>
migration-swarm report <run-id>
migration-swarm eval -m js-to-ts --manifest benchmarks/js_to_ts/manifest.yaml
```

Keys are read from the environment, `./.env` or `~/.migration-swarm/.env`:

| Provider | Key |
|---|---|
| Claude | `ANTHROPIC_API_KEY` |
| Gemini | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |
| OpenAI | `OPENAI_API_KEY` |

Runs are stored in `~/.migration-swarm/runs`.
