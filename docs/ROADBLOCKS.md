# Roadblocks and how to approach them (2026-12-01)

Findings come from the saved logs of the paid pilot runs on cheerio and yup (`evals/js-to-ts/`). The yup runs
`2026-11-30-yup-v3` and `-v4` also kept every raw model reply (`runs/<id>/replies/`). No new paid runs were
made for this note. Status: **done** means implemented and tested with mocked models, but not yet measured on a
real run. **Open** means not implemented.

**Update after the cancelled run of 2026-12-01 (`2026-12-01-yup`).** Batch judging was measured: the migrate
phase fell from 723 s to 336 s, with 7 rounds judging 2–4 candidates. The `this` rule misfired twice:
- Haiku added a `this` parameter to the constructor of a real class.
- On its degraded attempt Haiku typed `this` as `any`. A `this instanceof Foo` guard then narrows `this` to
  `{}`.

Both cases are now covered by the rule's wording. Hard files are now routed by triage (section 8).

## Where the time and money go (yup, `2026-11-30-yup-v4`: success, $1.35, 1,285 s)

| phase | time | cost |
|---|---:|---:|
| setup and contract | 47 s | ~$0.03 |
| Haiku workers and judge (migrate) | 723 s | ~$0.18 |
| Sonnet tail agent (3 leftover files) | 505 s | $1.12 |
| finalize | 10 s | – |

Worker outcomes across all 48 Haiku attempts: 23 accepted, 20 type errors, 3 cut off at the output limit, 1
with no usable output, and 1 rejected only for going over the escape budget.

---

## 1. `this` is typed `{}` in prototype-based classes (the main cause of type errors)

**Evidence.** TS2339 ("property does not exist on type") makes up 65 of the error lines. 46 of those are on type
`{}`: methods whose `this` TypeScript cannot type. Most are in `mixed.js` (28) and `string.js` (14). yup defines
its schema "classes" the pre-ES6 way, as `const proto = (SchemaType.prototype = { ... })` and
`inherits(StringSchema, MixedSchema, { ... })`.

**Constraint.** Converting to `class` changes the emitted JavaScript, which the judge rejects. It also changes
runtime behaviour: class methods are non-enumerable, and classes cannot be called without `new`.
`ThisType<T>` only applies to contextually typed object literals, so it does not help here.

**Approach (done).** Keep the function. Declare `interface Foo { ... }`, which merges with the function's name,
and give the constructor and each prototype method a `this: Foo` parameter. Those parameters are erased at
emit. We checked yup's exact patterns with the pinned TypeScript: zero strict errors, and the emitted JavaScript
is unchanged. Workers now get this as rule 7. They also get **their own file's declarations as TypeScript infers
them from the JavaScript**. For a constructor function those list the instance's fields and methods as a
`declare class`, which is exactly the interface the worker needs to write.

**Next (open).** Generate the interface and `this:` parameters deterministically from the inferred declarations
(as a codemod in the inference step), so the model only refines types. That would follow the
deterministic-first, LLM-for-the-rest pattern.

## 2. The judge is a serial bottleneck

**Evidence.** On yup the judge was busy for 445 of the 723 s of the migrate phase (62%), while up to 8 workers
waited on one lock. 25 test runs took 227 s (about 9 s each); type-checks took most of the rest. On cheerio, with
a faster test suite, the share was 21%.

**Approach (done): batch judging, as in a merge queue.** Candidates that arrive while the judge is busy are judged
together in one round: one type-check and one test run. The pack's `judge_round` already bisects when tests fail,
so a bad candidate costs about log₂(batch) extra runs. Tests rarely fail once the static checks pass, which is
when merge-queue batching pays off (see [Mergify](https://mergify.com/learn/merge-queue/batching) and
[Trunk](https://docs.trunk.io/merge-queue/concepts/batching)). The batch is capped at `judge_batch_max: 8`.
Candidates that are rejected statically never reach the tests.

**Measured.** The migrate phase on yup fell from 723 s to 336 s.

**Next (open).** Run the type-check of one batch while the previous batch's tests run. Also run the judge in
several workspaces (copies of the tree), so independent batches can be judged in parallel.

## 3. Large files get cut off at the output limit

**Evidence.** On yup, 3 of 48 attempts were cut off. Twice it was the *first* attempt, on the biggest files
(`mixed.js`, `object.js`). In one, the model replied "the draft's annotations were wrong in several places, so I
rewrote the file in full" despite the edit-format instruction, ran out of tokens, and produced nothing usable.

**Approaches.**
- *(done)* Enforce edits for large files (drafts over 200 lines). Aider's measurements show search/replace is the efficient format, and
  whole-file output both costs more and limits file size
  ([Aider edit formats](https://aider.chat/docs/more/edit-formats.html),
  [unified diffs](https://aider.chat/docs/unified-diffs.html)). Above a size threshold, drop the "or return the
  whole file" escape hatch from the prompt, and let the parser reject unfinished whole-file blocks quickly.
- *(open)* Split large files into function-level chunks, with skeleton first and bodies after. The C→Rust work
  ([EvoC2Rust](https://arxiv.org/pdf/2508.04295)) uses this to stay within output limits.
- *(already in place)* Edits that are complete before the cut-off point are applied.

## 4. The tail agent dominates cost and time

**Evidence.** $1.12 of $1.35 and 505 s of 1,285 s on yup: 21 Sonnet steps, about 3.4k output tokens and about
24 s per step. A Haiku agent fixed none of the 3 leftovers, so it is now off by default.

**Approaches (open).**
- *(done) Fewer round trips.* SWE-agent's interface design found that concise feedback and guarded edits help agents.
  Its edit command runs a linter and refuses syntactically broken edits
  ([SWE-agent ACI](https://princeton-nlp.github.io/SWE-agent/background/aci),
  [paper](https://arxiv.org/pdf/2405.15793)). For us: have `edit_file` return the file's new diagnostics, so an
  edit and its check cost one step instead of two.
- *Shrink what goes to the agent at all.* Problems 1 and 3 cause most of the leftovers. Every file the workers
  finish saves about $0.37 of agent time.
- *Start the agent earlier.* It waits until every worker is done. It could take a unit as soon as that unit runs
  out of worker attempts, which overlaps its 505 s with the workers' 723 s. This needs care, because it edits
  files the workers are still judging.

## 5. Type quality is below a single agent's

**Evidence.** On cheerio the maintainers' types match 7% of exported declarations with the swarm, against 31%
with Claude Code. The swarm also uses 31–42 casts per kLOC, against 23–30 for Claude Code, and degraded files
keep a few `any`.

**Approaches.**
- *(done for shipped types)* Show the package's own hand-written declarations (package.json `types`).
- *(open)* Use **DefinitelyTyped** declarations of the package itself when it ships none. yup 0.31 had
  `@types/yup` 0.29, written by the community before yup moved to TypeScript. These are the closest public
  description of the intended API.
- *(open)* Let the tail agent also improve degraded files, within a small budget.

## 6. Shared types drift as files migrate

**Evidence.** The up-front contract compiled when it was written, but once `ValidationError.js` was migrated it
reported `Cannot use namespace 'ValidationError' as a type`, in 5 places. The shared file belongs to no unit, so
no worker is asked to fix it.

**Approach (done).** Treat the shared types file as its own unit in the collateral and reopen logic, so the
steward is asked to repair it when an acceptance breaks it.

## 7. Model replies with nothing usable

**Evidence.** On the older yup run most Sonnet escalations returned no file and no applicable edits. Raw replies
are now saved. In the new design only 1 of 48 worker attempts had no usable output, and it was a cut-off, which
is problem 3.

**Approach.** Keep logging raw replies, and classify failures from them before changing the format.

## 8. The cheap model cannot do the central files

**Measured on 2026-12-01 (yup, `2026-12-01-yup-v7`).** Triage marked `mixed`, `object` and `array` as hard. Those
were exactly the 3 units the workers failed, and every unmarked unit passed. The Haiku phase took 229 s. The tail
agent finished the 3 in 20 calls for $1.19. The result: full success in 626 s, against Claude Code's 920 s.

**Evidence.** Every pilot run failed the same central files with Haiku. On yup these are `mixed` (the base class
every schema inherits from), `object`, `array` and `string`. On cheerio they are `parse5`, `traversing`,
`attributes` and `manipulation`. As a tool-using agent, Haiku fixed none of 3 such leftovers.

**Approach (done): triage.** One strong-model call marks these units hard from cheap facts (size, how many files
import them, patterns) and writes guidance for everyone. Hard units get one strong-model attempt, then the tail
agent, and are scheduled first. The other workers start with the guidance. This answers the question "should a
Sonnet lead decide what is hard and brief the Haiku workers". Live web research was left out: it adds per-search
fees and latency, and the facts that matter here (installed packages, their exported types, the code's patterns)
are given to the lead directly.

## 9. The mocked tests missed every bug the live runs found

**Evidence.** Every bug since 2026-11-30 got past the mocked tests and showed up only in a live run: the
judge-import shadowing, parallel tool calls racing, the `this instanceof` trap, markers pasted from a malformed
edit, and an added `module.exports` that crashed every test.

**Approach (done).** Make the local tests look like real runs:
- **Reply corpus** (`tests/test_reply_corpus.py`): all 329 raw worker replies saved by real runs, each with the
  draft it was given. Every case must parse without a crash, without markers, and with only the unit's own
  files, and must match its recorded outcome. With the marker fix switched off, it flags exactly the two real
  `manipulation.js` replies. Rebuild it with `tests/fixtures/replies/build_corpus.py`. This is the
  production-traces-as-regression-tests pattern of record-and-replay tools
  ([TraceOps](https://ioteverythin.github.io/TraceOps), [cendor-cassette](https://pypi.org/project/cendor-cassette/1.1.1/)).
- **Randomized edits** (`tests/test_edit_fuzz.py`): 500 seeded cases of exact, whitespace-shifted, ambiguous,
  missing and malformed edits, checked against invariants and an independent reference. It also catches the
  marker bug. This is in the style of [parso's diff fuzzer](https://sources.debian.org/src/parso/0.8.6-1/test/fuzz_diff_parser.py).
- **Real emitted-JS pairs** (`tests/fixtures/emitted`): the export rule must flag cheerio's two export-adding
  candidates and none of the 26 files accepted on yup; drift counts are pinned.
- **Prototype-pattern fixture** (`tests/fixtures/protorepo`, Docker): the real judge accepts the interface plus
  `this:` pattern workers are told to use, and rejects a `class` rewrite (drift) and an incomplete interface
  (TS2339).

Test count: 390 non-Docker (most are corpus cases, 0.6 s) and 13 Docker.

## 10. Plan runs and the 5-hour limit

**Evidence.** Three cheerio runs on the Claude plan on 2026-12-01 used up a Pro 5-hour window. Their Haiku calls
averaged 21k–31k input and 16k–24k output tokens each, against 7k–17k input and 5k output on API yup runs.
Two one-line calls through the plan path (2026-12-02) showed the CLI adds only about 690 tokens of cached
prompt per call, and its effort flag is passed through (`--effort`). The size comes from the work itself:
cheerio's large files, whole-file replies on first attempts, and the prompt additions (each unit's inferred
declarations, capped at 30k characters, and the triage guidance).

**Approach.** Treat plan runs as costing the same work as API runs. Budget about one full cheerio-size run per
Pro window, and ask before starting one. If plan-heavy use matters, lower the per-unit inferred-declaration cap
first: it is the largest prompt addition, and it is cached only across retries of the same unit.

## 11. Regression after v7 (diagnosed 2026-12-05)

**Evidence.** yup succeeded three runs in a row (v3, v4, v7). In each, Haiku failed only `mixed`, `object` and
`array`, and the tail agent finished them. From yup-api (2026-12-02) on, Haiku also failed files it used to pass
(`Reference`, `date`, `string`, `createValidation`, `number`). Their first-attempt errors show why:
- **A wrong shared-types import.** Four first attempts failed with TS2307 `Cannot find module
  '../__msw_shared_types__'`. The triage brief had started dictating one import path to every file
  ("`import type` from '../__msw_sh…'"). That path is right only for files in `src/util/`. v7's brief named no
  path.
- **Rule 7 misapplied.** Haiku merged a same-named interface into `Reference`, an exported class (TS2652, twice).
- **An unproven contract instruction.** "Declare the full mixin interface" arrived with the regression, and
  interfaces then failed to extend the contract's `BaseSchema` (TS2430).
- The lead runs failed for other reasons (a test-overlay bug, then hubs being reopened), so the lead phase is
  unproven.

**Changes.**
- Each worker is given the exact import line for the shared types file, computed from its own location.
- Triage may not state import paths.
- Rule 7 forbids same-named interfaces on classes.
- The contract instruction is reverted.
- The lead phase is off by default (`fixer.lead_hard: true` to try it).
- Polish runs only once every unit is converted.
- Kept: the bug fixes since v7 (the test overlay, markers, export rule, plan limits, the middle judging round,
  protected hubs).

## 12. yup on 2026-12-05: 25/26, the tail agent ran out of budget

**Evidence.** After the regression fix, Haiku failed only the 3 hard units again, as in the successful runs. Two
things kept the run from a full success:
- **Haiku's one attempt on each hard unit was useless:** every one was cut off or had no code block, in this run
  and in v7.
- **The tail agent worked one small edit per model step:** 29 steps (46 edits, 25 reads), about 21 s and $0.05
  each, and every edit triggered a full check including the tests. It fixed `mixed` and `array`, then hit its
  $1.50 cap on `object`.

**Changes.**
- Hard units skip the worker ladder when a tail agent exists and go straight to it.
- The agent gets `edit_many(path, edits)`: several changes to one file in one call, all or nothing, followed by
  one check. The prompt prefers it.
- The Agent SDK tool schema maps list arguments to arrays.

## 13. The swarm cost more than Claude Code on yup (2026-12-05)

**Evidence.** Run 12-05-yup2 succeeded: 26/26, 572/572 tests, $2.06, 1308 s. Claude Code: $1.56, 920 s. In every
yup run, Haiku and the planning calls cost about $0.25. The rest is the Sonnet tail agent on the 3 hard files.
The first pass took 29 steps, hit its $1.52 cap, and the re-plan round finished `object` for $0.25. Sonnet's bill
in this run:
- output, 97k tokens: about $0.97;
- cache writes, about 336k tokens: about $0.84. Every token that enters the context is written once at $2.50/M,
  the agent's own output included;
- cache reads, 3.4M tokens: about $0.34. Re-reading the context is cheap.

So the lever is what goes into the context, not how long it stays there. Clearing old tool results would save
reads and cost a rewrite. The context mostly grew from repeats:
- **re-reads:** about 25–29 `read_file` calls of up to 300 lines each, because an edit result never showed the new
  lines;
- **repeated problems:** every edit returned up to 30 problems in full, mostly the same ones as the last check.

**Changes.**
- Edit results show the edited regions with their new line numbers (±2 lines, 60 lines at most). The prompt says to
  re-read only parts not yet seen.
- `check()` shows a problem in full once. Later it is one short line under "still present", matched with line
  numbers ignored.
- `agent_steps.jsonl` records each step's tokens by kind (`out`, `write`, `read`, `uncached`). With the live
  transcript (`live/__fixer__.jsonl`), the next run shows exactly what each step paid for.
