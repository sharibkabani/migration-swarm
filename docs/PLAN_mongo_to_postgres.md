# Plan: `mongo-to-pg` pack (draft, for approval before any code)

Goal: migrate a Node application's data layer from MongoDB (Mongoose or the `mongodb` driver) to PostgreSQL. The
app must behave the same, and its own test suite is the oracle, run against a real Postgres in Docker. This is
the engine's second pack. It uses the existing core hooks, and needs no core changes so far.

## How it maps onto the core

| core step | js-to-ts today | mongo-to-pg |
|---|---|---|
| analyze | files and import graph | Mongoose models (schemas, refs, indexes, hooks) and every query site (`find`, `aggregate`, `populate`, `updateOne`, transactions, …), plus a graph of which modules use which model |
| setup | tsc toolchain, baseline tests | Docker: baseline tests against MongoDB as the repo runs them (often `mongodb-memory-server`), then a Postgres service container for candidates |
| **contract** (strong model, up front) | shared types file | **the relational schema**: tables, columns, foreign keys, indexes, and a per-field choice of child table or JSONB for embedded documents, as a SQL migration, plus the typed row and query interfaces. The judge checks it applies cleanly to an empty Postgres |
| triage | hard units, guidance | hard units: aggregation pipelines, `$lookup`/`populate` chains, transactions, text and geo search, change streams. Guidance: the schema conventions, ObjectId → UUID, dates → `timestamptz` |
| workers (cheap model) | one file → `.ts` | one data-access module → its queries rewritten against the contract schema in the target client |
| judge | strict tsc, escape budgets, emitted-JS drift, tests | (1) no `mongoose`/`mongodb` imports left in migrated units; (2) the schema migration applies; (3) type-check if the repo is TS; (4) **the repo's tests pass against Postgres**, with failures bisected to units as today; (5) test assertions unchanged (see below) |
| tail agent / polish | same | same, with tools to read, edit, and run checks and tests against Postgres |

## The hard part: tests touch the database too

Mongo-backed test suites seed data through the models (`User.create(...)`) and often start
`mongodb-memory-server`. Under "tests are read-only" they could never pass. Proposal: test **assertions** stay
protected, and the judge compares test files structurally (every `expect`/`assert` call and its arguments are
unchanged). **Fixture and setup code** that talks to the database is migrated like any unit. That is the one
new judge rule this pack needs.

## Benchmark

- **Ground truth:** Infisical migrated MongoDB → PostgreSQL in open source. It is large, so we would likely use
  a slice of it.
- **Without ground truth:** 3–5 small or medium open-source Node apps with Mongoose and a real test suite, chosen
  like the js-to-ts benchmark (stable baseline tests, 3/3 identical runs).
- **Systems:** the swarm against a single Claude Code agent, as for js-to-ts. Metrics: success (tests pass on
  Postgres), files migrated, cost, wall time, and schema similarity to ground truth where there is one.

## Out of scope for the first version

Moving production data. Optionally a later stage could generate the ETL script (export, transform, load) and
check it on the test fixtures with row counts and checksums. The first version only proves the code works on
Postgres, with tests seeding their own data.

## Decisions needed from you

1. **Target client:** Knex (SQL builder; I believe Infisical's choice, which would make the ground truth
   comparable), Drizzle (typed, popular), Prisma (schema file plus generated client: an extra build step in the
   judge), or raw `pg`. Recommendation: **Knex first**.
2. **Data migration script:** in scope now or later? Recommendation: **later**.
3. **Test policy:** the protected-assertions rule above. Recommendation: **yes**.
4. **Language:** Node/TypeScript only to start (Mongoose). Python (pymongo → SQLAlchemy) as a later pack.
