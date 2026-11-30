import json

from migration_swarm.migrations.js_to_ts.setup_step import package_types


def test_package_types_reads_shipped_declarations_inside_the_repo_only(tmp_path):
    (tmp_path / "types").mkdir()
    (tmp_path / "types" / "index.d.ts").write_text("export declare const a: number;\n")
    (tmp_path / "package.json").write_text(json.dumps({"types": "types/index.d.ts"}))
    assert package_types(tmp_path) == {"path": "types/index.d.ts", "text": "export declare const a: number;\n"}
    (tmp_path / "package.json").write_text(json.dumps({"typings": "../outside.d.ts"}))
    (tmp_path.parent / "outside.d.ts").write_text("x")
    assert package_types(tmp_path) is None
    (tmp_path / "package.json").write_text(json.dumps({"name": "x"}))
    assert package_types(tmp_path) is None
