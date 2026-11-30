import json

import pytest

from migration_swarm.migrations.js_to_ts.tools import run_tool


@pytest.mark.docker
def test_inference_returns_only_improved_drafts_without_any(tmp_path):
    (tmp_path / "tsconfig.json").write_text(json.dumps({"compilerOptions": {"strict": True, "allowJs": True}}))
    files = ["use.cjs", "already.mjs"]
    (tmp_path / "files.json").write_text(json.dumps({"files": files}))
    source = "function plus(x, y) { return x * 2 + y.thing; }\n"
    (tmp_path / files[0]).write_text(source)
    (tmp_path / files[1]).write_text("export const n = 1;\n")
    result = run_tool(tmp_path, "node /opt/msw/scripts/infer.mjs tsconfig.json files.json")
    assert result.ok, result.output
    seeds = json.loads(result.output)
    assert list(seeds) == ["use.cjs"]
    seed = seeds["use.cjs"]
    assert seed["after"] < seed["before"]
    draft = seed["files"]["use.cts"]
    assert "x: number" in draft and "any" not in draft
    assert (tmp_path / files[0]).read_text() == source
    assert not (tmp_path / "use.cts").exists()


@pytest.mark.docker
def test_inference_promotes_jsdoc_and_member_types(tmp_path):
    (tmp_path / "tsconfig.json").write_text(json.dumps({"compilerOptions": {"strict": True, "allowJs": True}}))
    (tmp_path / "files.json").write_text(json.dumps({"files": ["doc.mjs", "cls.mjs"]}))
    (tmp_path / "doc.mjs").write_text("/** @param {string} name @returns {number} */\nexport function len(name) { return name.length; }\n")
    (tmp_path / "cls.mjs").write_text("export class Box { constructor() { this.value = 1; } }\n")
    result = run_tool(tmp_path, "node /opt/msw/scripts/infer.mjs tsconfig.json files.json")
    assert result.ok, result.output
    seeds = json.loads(result.output)
    assert "name: string" in seeds["doc.mjs"]["files"]["doc.mts"]
    assert seeds["doc.mjs"]["after"] == 0
    assert "value: number;" in seeds["cls.mjs"]["files"]["cls.mts"]
    assert seeds["cls.mjs"]["after"] == 0
