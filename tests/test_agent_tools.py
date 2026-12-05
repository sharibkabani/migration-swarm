"""Tail-agent tools: edit_many (several edits, one check, all or nothing, edited lines shown), check() output that
does not repeat problems in full, and the Agent SDK tool schema."""

import importlib
import types

from migration_swarm.core import plan_llm
from migration_swarm.core.budget import CostMeter
from migration_swarm.core.context import RepoSpec, RunContext

fixer_mod = importlib.import_module("migration_swarm.migrations.js_to_ts.fixer")


def _tools(tmp_path, monkeypatch):
    (tmp_path / "lib").mkdir()
    ctx = RunContext("r", "js-to-ts", tmp_path / "run", tmp_path, str(tmp_path), RepoSpec("node:22", "", "", "other", ["lib"], []),
                     {"escape_budgets": {"as_cast": 5, "non_null_assertion": 5}}, CostMeter(1.0, {}))
    (tmp_path / "run").mkdir()
    ctx.git = lambda *a, **k: "function f(a) {\n  return a + 1;\n}\nfunction g(b) {\n  return b;\n}\n"
    checks = []
    monkeypatch.setattr(fixer_mod, "static_verdicts",
                        lambda c, s, groups, cands, lifted: checks.append(dict(cands)) or (
                            {u: types.SimpleNamespace(reasons=[]) for u in cands}, []))
    monkeypatch.setattr(fixer_mod, "tests_with", lambda *a: "tests pass")
    monkeypatch.setattr(fixer_mod, "write_unit", lambda *a: None)
    monkeypatch.setattr(fixer_mod, "revert_unit", lambda *a: None)
    setup = {"setup_commit": "abc", "shared_types_path": "lib/__msw_shared_types__.ts", "module_style": "cjs"}
    units = {"lib/a.js": {"status": "failed", "attempts": 3, "history": [{"reasons": ["x"], "output_files": None}]}}
    _, _, tools, collect = fixer_mod.fixer(ctx, setup, {"lib/a.js": ["lib/a.js"]}, ["lib/a.js"], units)
    return {t.__name__: t for t in tools}, collect, checks


def test_edit_many_applies_all_edits_with_one_check(tmp_path, monkeypatch):
    t, collect, checks = _tools(tmp_path, monkeypatch)
    before = len(checks)
    out = t["edit_many"]("lib/a.ts", [{"search": "function f(a)", "replace": "function f(a: number): number"},
                                      {"search": "function g(b)", "replace": "function g(b: string): string"}])
    assert out.startswith("edited (2 changes)") and len(checks) == before + 1          # one check for both
    draft = collect()[0]["lib/a.js"]["files"]["lib/a.ts"]
    assert "f(a: number): number" in draft and "g(b: string): string" in draft


def test_edit_many_is_all_or_nothing(tmp_path, monkeypatch):
    t, collect, _ = _tools(tmp_path, monkeypatch)
    out = t["edit_many"]("lib/a.ts", [{"search": "function f(a)", "replace": "function f(a: number)"},
                                      {"search": "not in the file", "replace": "x"}])
    assert "edit 2 of 2" in out and "nothing was applied" in out
    assert "a: number" not in collect()[0]["lib/a.js"]["files"]["lib/a.ts"]


def test_edit_result_shows_the_edited_lines_with_new_numbers(tmp_path, monkeypatch):
    t, _, _ = _tools(tmp_path, monkeypatch)
    out = t["edit_many"]("lib/a.ts", [{"search": "function g(b)", "replace": "// typed\nfunction g(b: string): string"}])
    assert "    4 // typed\n    5 function g(b: string): string" in out
    assert "    1 function f(a)" not in out                     # only the edited region (and 2 lines around it)


def test_check_shows_a_problem_in_full_once_then_as_a_short_line():
    seen: set[str] = set()
    long = "lib/a.ts:10 TS2322: Type 'string' is not assignable to type 'number'." + " detail" * 40
    first = fixer_mod._report([long], seen)
    assert first == long[:500]
    again = fixer_mod._report([long.replace(":10 ", ":12 "), "lib/a.ts:3 TS7006: new"], seen)  # the line moved
    assert again.startswith("lib/a.ts:3 TS7006: new\nstill present (1, shown in full before):")
    assert "lib/a.ts:12 TS2322" in again and len(again) < 250


def test_tool_schema_for_the_agent_sdk_maps_lists_and_optional_ints():
    def edit_many(path: str, edits: "list[dict]") -> str:
        """x"""

    def read_file(path: str, start: int = 1, end: "int | None" = None) -> str:
        """x"""

    s = plan_llm.tool_schema(edit_many)
    assert s["properties"]["edits"] == {"type": "array", "items": {"type": "object"}} and s["required"] == ["path", "edits"]
    r = plan_llm.tool_schema(read_file)
    assert r["properties"]["start"] == {"type": "integer"} and r["properties"]["end"] == {"type": "integer"}
    assert r["required"] == ["path"]
