"""Retries as SEARCH/REPLACE edits against the previous (rejected) attempt."""

from migration_swarm.migrations.js_to_ts.prompts import parse_worker_output

PREV = {"lib/a.ts": "export function f(x) {\n  return x.y;\n}\nexport const g = (z) => z;\n"}


def edit(path, search, replace):
    return f"<<<<<<< SEARCH {path}\n{search}=======\n{replace}>>>>>>> REPLACE\n"


def test_edits_apply_to_previous_attempt():
    text = (edit("lib/a.ts", "export function f(x) {\n", "export function f(x: { y: number }): number {\n")
            + "\n" + edit("lib/a.ts", "export const g = (z) => z;\n", "export const g = (z: string): string => z;\n"))
    files, reqs, problems = parse_worker_output(text, ["lib/a.js"], PREV)
    assert problems == [] and reqs == []
    assert files["lib/a.ts"] == ("export function f(x: { y: number }): number {\n  return x.y;\n}\n"
                                 "export const g = (z: string): string => z;\n")


def test_fenced_edits_and_json_requests():
    text = ("```ts\n" + edit("lib/a.ts", "  return x.y;\n", "  return x.y as number;\n") + "```\n"
            '```json\n{"shared_type_requests": [{"name": "Y", "definition": "export type Y = 1;"}]}\n```')
    files, reqs, problems = parse_worker_output(text, ["lib/a.js"], PREV)
    assert problems == [] and "x.y as number" in files["lib/a.ts"] and reqs[0]["name"] == "Y"


def test_edit_that_does_not_match_drops_the_file_with_a_clear_reason():
    text = edit("lib/a.ts", "return x.z;\n", "return 1;\n")
    files, _, problems = parse_worker_output(text, ["lib/a.js"], PREV)
    assert files == {}
    assert any("was not found" in p for p in problems) and any("no edits that applied" in p for p in problems)
    ambiguous = {"lib/a.ts": "a;\na;\n"}
    _, _, problems = parse_worker_output(edit("lib/a.ts", "a;\n", "b;\n"), ["lib/a.js"], ambiguous)
    assert any("matches 2 places" in p for p in problems)


def test_full_file_block_beats_edits_and_works_without_previous():
    text = "```ts\n// file: lib/a.ts\nexport const k = 1;\n```\n" + edit("lib/a.ts", "  return x.y;\n", "  return 2;\n")
    files, _, problems = parse_worker_output(text, ["lib/a.js"], PREV)
    assert files["lib/a.ts"] == "export const k = 1;\n" and problems == []
    files, _, problems = parse_worker_output("```ts\n// file: lib/a.ts\nexport const k = 1;\n```", ["lib/a.js"])
    assert files["lib/a.ts"] == "export const k = 1;\n" and problems == []


def test_retry_preserves_feedback_for_the_exact_draft_after_cutoffs():
    from migration_swarm.core.graph import retry_context

    history = [{"output_files": {"lib/a.ts": "older"}, "reasons": ["stale"]},
               {"output_files": PREV, "reasons": ["TS2322 at line 2"]},
               {"output_files": None, "reasons": ["cut off"]}]
    assert retry_context(history) == {"previous": PREV, "reasons": ["TS2322 at line 2", "cut off"]}
    seed = {"inferred": True, "previous": PREV, "reasons": ["TS7006"]}
    assert retry_context([], seed) == seed
    assert retry_context(history[-1:], seed)["reasons"] == ["TS7006", "cut off"]


def test_prompt_selects_one_output_format():
    from migration_swarm.migrations.js_to_ts.prompts import EDIT_FORMAT, FULL_FORMAT, worker_messages

    args = dict(style="cjs", shared_path="shared.ts", files={"lib/a.js": "f(1)"},
                deps_dts={}, shared_types=None, dependents=[], degraded=False)
    first, _ = worker_messages(**args, retry=None)
    retry, _ = worker_messages(**args, retry={"previous": PREV, "reasons": ["type error"]})
    assert FULL_FORMAT in first and EDIT_FORMAT not in first
    assert EDIT_FORMAT in retry and FULL_FORMAT not in retry
    big, _ = worker_messages(**args, retry={"previous": {"lib/a.ts": "x;\n" * 300}, "reasons": ["type error"]})
    assert "Do NOT return the complete file" in big and FULL_FORMAT not in big


def test_parsed_edit_outcomes():
    for reply, expected in [
        (edit("lib/a.ts", "  return x.y;\n", "  return 2;\n"), "applied_edit"),
        (edit("lib/a.ts", "absent\n", "value\n"), "rejected_edit"),
        ("no blocks", "no_usable_output"),
        ("```ts\nexport const x = 1;\n```", "full_file"),
    ]:
        outcomes = {}
        parse_worker_output(reply, ["lib/a.js"], PREV, outcomes=outcomes)
        assert outcomes == {"lib/a.ts": expected}


def test_deterministic_zero_error_draft_skips_llm_or_falls_back_on_rejection(tmp_path):
    import asyncio, json, types
    from migration_swarm.core import config, graph
    from migration_swarm.core.budget import CostMeter
    from migration_swarm.core.context import RepoSpec, RunContext

    class FakeLLM:
        def __init__(self):
            self.calls = []
        def model_for(self, role):
            return f"fake:{role}"
        async def complete(self, role, system, user, **_):
            self.calls.append((role, user))
            return types.SimpleNamespace(text="```ts\n// file: a.ts\nexport const a: number = 1;\n```",
                                         stop_reason="end_turn", cost_usd=0.01, model="fake:worker",
                                         usage=types.SimpleNamespace(prompt_tokens=10, output_tokens=10))

    def make_ctx(name, reject_first):
        rd, wd = tmp_path / f"{name}_run", tmp_path / f"{name}_work"
        rd.mkdir(); wd.mkdir()
        (wd / "a.js").write_text("export const a = 1;\n")
        cfg = config.load(budget_usd=1.0, concurrency=1)
        ctx = RunContext(name, "js-to-ts", rd, wd, str(wd), RepoSpec("node:22", "", "", "other", ["."], []),
                         cfg, CostMeter(1.0, cfg["prices"]))
        ctx.llm = FakeLLM()
        seen = {"n": 0}
        pack = types.SimpleNamespace(
            ESCAPE_KEYS=[],
            analyze=lambda _c: {"files": ["a.js"], "edges": {"a.js": []}, "loc": {"a.js": 1}, "total_loc": 1, "cycles": []},
            setup=lambda _c: {"initial_drafts": {"a.js": {"files": {"a.ts": "export const a: number = 1;\n"}, "reasons": []}}},
            worker_prompt=lambda _c, _s, _fs, retry, _d: ("sys", json.dumps(retry)),
            parse_worker_output=lambda text, exp, prev, outcomes=None: ({"a.ts": "export const a: number = 1;\n"}, [], []),
            judge=lambda _c, _s, _uf, cands, _a, _l: {"a.js": (
                {"accepted": False, "reasons": ["drift"], "escapes": {}}
                if reject_first and (seen.__setitem__("n", seen["n"] + 1) or seen["n"] == 1)
                else {"accepted": True, "reasons": [], "escapes": {}})},
            finalize=lambda _c, _s: {},
        )
        return ctx, pack

    ctx_ok, pack_ok = make_ctx("fast", False)
    asyncio.run(graph.execute(ctx_ok, pack_ok))
    rep_ok = json.loads((ctx_ok.run_dir / "report.json").read_text())
    assert ctx_ok.llm.calls == []
    assert rep_ok["result"]["files_by_status"] == {"accepted": 1}
    assert rep_ok["files"][0]["model"] == "deterministic"

    ctx_fb, pack_fb = make_ctx("fallback", True)
    asyncio.run(graph.execute(ctx_fb, pack_fb))
    rep_fb = json.loads((ctx_fb.run_dir / "report.json").read_text())
    assert len(ctx_fb.llm.calls) == 1
    assert "drift" in ctx_fb.llm.calls[0][1]
    assert rep_fb["result"]["files_by_status"] == {"accepted": 1}


def test_edit_matches_despite_indentation_drift_and_partial_edits_are_kept():
    prev = {"lib/a.ts": "function f(x) {\n    if (x) {\n        return x.y;\n    }\n}\n"}
    text = (edit("lib/a.ts", "  if (x) {\n      return x.y;\n", "    if (x) {\n        return x.y as number;\n")
            + edit("lib/a.ts", "absent\n", "nope\n"))
    files, _, problems = parse_worker_output(text, ["lib/a.js"], prev)
    assert files["lib/a.ts"] == "function f(x) {\n    if (x) {\n        return x.y as number;\n    }\n}\n"
    assert len(problems) == 1 and "edit 2" in problems[0] and "not applied" in problems[0]


def test_an_edit_block_with_two_separators_is_rejected_not_pasted_into_the_file():
    # seen from Haiku on cheerio: the second ======= became part of the replacement and broke the file
    reply = ("<<<<<<< SEARCH lib/a.ts\n  return x.y;\n=======\n  return x.y as number;\n=======\n  return 2;\n"
             ">>>>>>> REPLACE\n")
    files, _, problems = parse_worker_output(reply, ["lib/a.js"], PREV)
    assert files == {} and any("malformed" in p for p in problems)
    full = "```ts\n// file: lib/a.ts\nconst a = 1;\n=======\nconst b = 2;\n```"
    files, _, problems = parse_worker_output(full, ["lib/a.js"], PREV)
    assert files == {} and any("markers" in p for p in problems)


def test_each_worker_gets_the_exact_shared_types_import_for_its_location():
    """yup regressed when a triage brief dictated '../__msw_shared_types__' to every file: files directly in src/
    failed their first attempt with TS2307. The specifier is computed per file."""
    from migration_swarm.migrations.js_to_ts.prompts import shared_import, worker_messages
    shared = "src/__msw_shared_types__.ts"
    assert shared_import("src/string.js", shared, "esm-bundled") == "./__msw_shared_types__"
    assert shared_import("src/util/reach.js", shared, "esm-bundled") == "../__msw_shared_types__"
    assert shared_import("src/a/b/c.js", shared, "esm-node") == "../../__msw_shared_types__.js"
    assert shared_import("lib/x.js", "lib/__msw_shared_types__.ts", "cjs") == "./__msw_shared_types__"
    _, user = worker_messages(style="esm-bundled", shared_path=shared, files={"src/string.js": "x"}, deps_dts={},
                              shared_types="export type A = 1;", dependents=[], retry=None, degraded=False)
    assert "from './__msw_shared_types__';" in "".join(user)
