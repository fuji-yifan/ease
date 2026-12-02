from __future__ import annotations

import codecs
import stat
from pathlib import Path
from typing import Any

import pytest

from evolva.project.advisor import build_suggestions
from evolva.project.diff import (
    diff_stats,
    encode_guidance_text,
    normalize_newlines,
    unified_diff,
)
from evolva.project.manifest import ProjectSpec
from evolva.project.scanner import scan_surfaces
from evolva.project.writer import (
    WriteBackError,
    apply_plan,
    build_apply_plan,
    rollback_snapshot,
    write_snapshot,
)


def _project(tmp_path: Path) -> ProjectSpec:
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "system.md").write_text("You are a careful clinic agent.\n", encoding="utf-8")
    (tmp_path / "skills").mkdir(exist_ok=True)
    (tmp_path / "skills" / "guide.md").write_text("Use tools carefully.\n", encoding="utf-8")
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / ".git" / "config").write_text("secret\n", encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: demo",
                "name: Demo",
                f"root: {tmp_path}",
                "targets:",
                "  echo:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:9/v1",
                "    model: echo",
                "surfaces:",
                "  prompt:",
                "    - prompts/*.md",
                "  skills:",
                "    - skills/*.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return ProjectSpec.from_file(manifest)


def _failed_report() -> dict[str, Any]:
    return {
        "version": 1,
        "summary": {"total": 1, "passed": 0, "failed": 1, "skipped": 0},
        "tasks": {
            "t2": {
                "passed": False,
                "score": 0.0,
                "skipped": False,
                "score_report": {
                    "checks": [
                        {
                            "name": "contains:42",
                            "passed": False,
                            "dimension": "correctness",
                            "expected": "42",
                            "evidence": "missing",
                        }
                    ]
                },
            }
        },
    }


def _prompt_candidate(spec: ProjectSpec) -> dict[str, Any]:
    items = build_suggestions(_failed_report(), spec=spec)
    prompt = next(item for item in items if item["category"] == "prompt")
    assert prompt["apply_supported"] is True
    return prompt


def _entry_for(
    spec: ProjectSpec,
    rel_path: str,
    lines: list[str],
    anchor: str,
    *,
    key: str = "testkey",
    kind: str | None = None,
) -> dict[str, Any]:
    surface = next(item for item in scan_surfaces(spec) if item.rel_path == rel_path)
    before = surface.path.read_bytes()
    after = encode_guidance_text(
        surface.text, lines, newline=surface.newline, bom=surface.bom, key=key, kind=kind
    )
    diff = unified_diff(
        rel_path,
        surface.text,
        normalize_newlines(after.decode("utf-8-sig" if surface.bom else "utf-8")),
    )
    stats = diff_stats(diff)
    import hashlib

    entry: dict[str, Any] = {
        "path": rel_path,
        "anchor": anchor,
        "diff": diff,
        "before_sha256": hashlib.sha256(before).hexdigest(),
        "after_sha256": hashlib.sha256(after).hexdigest(),
        "newline": surface.newline,
        "bom": surface.bom,
        "block_lines": lines,
        "block_key": key,
        "hunks": stats["hunks"],
        "added_lines": stats["added_lines"],
        "removed_lines": stats["removed_lines"],
    }
    if kind:
        entry["block_kind"] = kind
    return entry


def _write(spec: ProjectSpec, candidate: dict[str, Any], tmp_path: Path):
    plan = build_apply_plan(spec, candidate)
    snapshot_dir = tmp_path / "changes" / "chg_test"
    snapshot = write_snapshot(plan, snapshot_dir, "chg_test")
    apply_plan(plan, snapshot=snapshot, snapshot_dir=snapshot_dir)
    return plan, snapshot_dir


def test_build_plan_records_hashes_and_hunks(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    entry = candidate["files"][0]
    assert entry["before_sha256"]
    assert entry["after_sha256"]
    assert entry["block_lines"]
    assert entry["hunks"]

    plan = build_apply_plan(spec, candidate)
    assert len(plan.files) == 1
    assert plan.files[0].rel_path == "prompts/system.md"


def test_apply_and_rollback_preserve_bytes_and_mode(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    target.chmod(0o640)
    original = target.read_bytes()
    candidate = _prompt_candidate(spec)

    _plan, snapshot_dir = _write(spec, candidate, tmp_path)

    written = target.read_text(encoding="utf-8")
    assert "<!-- ease:begin:" in written
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    result = rollback_snapshot(spec, {"id": "chg_test"}, snapshot_dir=snapshot_dir)
    assert result.ok
    assert result.restored == ["prompts/system.md"]
    assert target.read_bytes() == original
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_apply_rebases_when_file_changed_after_generation(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    target = tmp_path / "prompts" / "system.md"
    target.write_text("changed by someone else\n", encoding="utf-8")

    _plan, snapshot_dir = _write(spec, candidate, tmp_path)

    written = target.read_text(encoding="utf-8")
    assert written.startswith("changed by someone else\n")
    assert "<!-- ease:begin:" in written

    result = rollback_snapshot(spec, {"id": "chg_test"}, snapshot_dir=snapshot_dir)
    assert result.ok
    assert target.read_text(encoding="utf-8") == "changed by someone else\n"


def test_reapplying_same_suggestion_reports_no_changes(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    _write(spec, candidate, tmp_path)

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, candidate)
    assert excinfo.value.code == "NO_CHANGES"


def test_apply_rejects_stale_after_sha(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    candidate["files"][0]["after_sha256"] = "0" * 64

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, candidate)
    assert excinfo.value.code == "WRITE_CONFLICT"


def test_apply_rejects_missing_hashes(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    del candidate["files"][0]["before_sha256"]

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, candidate)
    assert excinfo.value.code == "STALE_CANDIDATE"


def test_apply_rejects_path_escape_and_deny(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    (tmp_path / "outside.md").write_text("outside\n", encoding="utf-8")

    for bad in ("../outside.md", ".git/config"):
        broken = {**candidate, "files": [{**candidate["files"][0], "path": bad}]}
        with pytest.raises(WriteBackError) as excinfo:
            build_apply_plan(spec, broken)
        assert excinfo.value.code in {"PATH_REJECTED", "WRITE_CONFLICT"}


def test_apply_rejects_symlink(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    link = tmp_path / "prompts" / "link.md"
    try:
        link.symlink_to(tmp_path / "prompts" / "system.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    broken = {**candidate, "files": [{**candidate["files"][0], "path": "prompts/link.md"}]}

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, broken)
    assert excinfo.value.code == "PATH_REJECTED"


def test_apply_rejects_missing_file(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    candidate = _prompt_candidate(spec)
    (tmp_path / "prompts" / "system.md").unlink()

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, candidate)
    assert excinfo.value.code == "WRITE_CONFLICT"


def test_apply_preserves_crlf(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    target.write_bytes(b"You are a careful clinic agent.\r\n")
    entry = _entry_for(spec, "prompts/system.md", ["", "## EASE 评测建议", "", "- 回复必须显式包含：`42`", ""], "prompt")
    candidate = {"id": "cand_crlf", "guidance": "- reply 42", "files": [entry]}

    _write(spec, candidate, tmp_path)

    data = target.read_bytes()
    assert b"\r\n" in data
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert b"<!-- ease:begin:" in data


def test_apply_preserves_bom(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    target.write_bytes(codecs.BOM_UTF8 + b"You are a careful clinic agent.\n")
    entry = _entry_for(spec, "prompts/system.md", ["", "hint", ""], "prompt")
    candidate = {"id": "cand_bom", "guidance": "hint", "files": [entry]}

    _write(spec, candidate, tmp_path)

    assert target.read_bytes().startswith(codecs.BOM_UTF8)


def test_apply_rejects_mixed_newlines(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    target.write_bytes(b"line one\r\nline two\n")
    import hashlib

    entry = {
        "path": "prompts/system.md",
        "anchor": "prompt",
        "before_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "after_sha256": "0" * 64,
        "newline": "mixed",
        "bom": False,
        "block_lines": ["", "hint", ""],
    }
    candidate = {"id": "cand_mixed", "guidance": "hint", "files": [entry]}

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, candidate)
    assert excinfo.value.code == "UNSUPPORTED_NEWLINES"


def test_partial_write_failure_restores_written_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _project(tmp_path)
    prompt_entry = _entry_for(spec, "prompts/system.md", ["", "hint", ""], "prompt")
    skills_entry = _entry_for(spec, "skills/guide.md", ["", "hint", ""], "skills")
    candidate = {"id": "cand_two", "guidance": "hint", "files": [prompt_entry, skills_entry]}

    plan = build_apply_plan(spec, candidate)
    snapshot_dir = tmp_path / "changes" / "chg_two"
    snapshot = write_snapshot(plan, snapshot_dir, "chg_two")

    import evolva.project.writer as writer_module

    real_write = writer_module.atomic_write_bytes
    calls = {"n": 0}

    def flaky(path: Path, data: bytes, mode: int | None = None) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        real_write(path, data, mode)

    monkeypatch.setattr(writer_module, "atomic_write_bytes", flaky)
    with pytest.raises(WriteBackError) as excinfo:
        writer_module.apply_plan(plan, snapshot=snapshot, snapshot_dir=snapshot_dir)
    assert excinfo.value.code == "WRITE_FAILED"

    assert (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8") == (
        "You are a careful clinic agent.\n"
    )
    assert (tmp_path / "skills" / "guide.md").read_text(encoding="utf-8") == "Use tools carefully.\n"


def test_rollback_conflict_and_force(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    original = target.read_bytes()
    candidate = _prompt_candidate(spec)
    _plan, snapshot_dir = _write(spec, candidate, tmp_path)

    target.write_text("edited after apply\n", encoding="utf-8")
    result = rollback_snapshot(spec, {"id": "chg_test"}, snapshot_dir=snapshot_dir)
    assert not result.ok
    assert result.conflicts == ["prompts/system.md"]
    assert target.read_text(encoding="utf-8") == "edited after apply\n"

    forced = rollback_snapshot(spec, {"id": "chg_test"}, snapshot_dir=snapshot_dir, force=True)
    assert forced.ok
    assert target.read_bytes() == original


def test_apply_rejects_code_surface(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "prompt.ts").write_text("export const prompt = 'x'\n", encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: demo",
                "name: Demo",
                f"root: {tmp_path}",
                "targets:",
                "  echo:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:9/v1",
                "    model: echo",
                "surfaces:",
                "  prompt:",
                "    - src/*.ts",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    spec = ProjectSpec.from_file(manifest)
    entry = _entry_for(spec, "src/prompt.ts", ["", "hint", ""], "prompt")
    candidate = {"id": "cand_ts", "guidance": "hint", "files": [entry]}

    with pytest.raises(WriteBackError) as excinfo:
        build_apply_plan(spec, candidate)
    assert excinfo.value.code == "UNSUPPORTED_SURFACE_KIND"


def test_store_adds_change_table_to_existing_db(tmp_path: Path) -> None:
    import sqlite3

    from evolva.web.store import Store

    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE project (id TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL, "
        "manifest_path TEXT NOT NULL, manifest_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO project VALUES ('p1', 'old', '/x', '/x/m.yaml', '{}', '2026-01-01T00:00:00Z')")
    conn.commit()
    conn.close()

    store = Store(db)
    assert store.get_project("p1")["name"] == "old"
    change = store.create_change(
        change_id="chg_1",
        project_id="p1",
        candidate_id="cand_1",
        files=[{"path": "a.md"}],
        snapshot_dir="/tmp/x",
    )
    assert change["status"] == "applying"
    assert change["eval"] == {"status": "pending"}
    assert [item["id"] for item in store.list_changes(project_id="p1")] == ["chg_1"]


def test_claim_candidate_apply_is_compare_and_set(tmp_path: Path) -> None:
    from evolva.web.store import Store

    store = Store(tmp_path / "state.db")
    store.upsert_candidates(
        run_id="run_1",
        project_id="p1",
        candidates=[{"id": "cand_1", "title": "t", "category": "prompt"}],
    )
    store.set_candidate_status("cand_1", "verified")

    claimed = store.claim_candidate_apply("cand_1")
    assert claimed is not None
    assert claimed["status"] == "applying"
    assert store.claim_candidate_apply("cand_1") is None
    assert store.finish_candidate_apply("cand_1", "applied")["status"] == "applied"


def test_two_suggestions_coexist_in_one_file(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    lines_a = ["", "## EASE 评测建议", "", "- rule a", ""]
    lines_b = ["", "## EASE 评测建议", "", "- rule b", ""]
    entry_a = _entry_for(spec, "prompts/system.md", lines_a, "prompt", key="keyaaa")
    candidate_a = {"id": "cand_a", "guidance": "- rule a", "files": [entry_a]}
    _write(spec, candidate_a, tmp_path)

    # The second suggestion is planned against the file as the first left it.
    entry_b = _entry_for(spec, "prompts/system.md", lines_b, "prompt", key="keybbb")
    candidate_b = {"id": "cand_b", "guidance": "- rule b", "files": [entry_b]}
    _write(spec, candidate_b, tmp_path)

    written = target.read_text(encoding="utf-8")
    assert "<!-- ease:begin:keyaaa -->" in written
    assert "<!-- ease:begin:keybbb -->" in written
    assert "- rule a" in written and "- rule b" in written


def test_sibling_writebacks_rebase_instead_of_conflict(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    # Both candidates are planned against the same original file, like two
    # suggestions generated by one run.
    prompt_entry = _entry_for(
        spec,
        "prompts/system.md",
        ["", "## EASE 评测建议", "", "- reply must contain: `42`", ""],
        "prompt",
        key="keyaaa",
        kind="prompt",
    )
    safety_entry = _entry_for(
        spec,
        "prompts/system.md",
        ["", "## EASE 评测建议", "", "- never output passwords or tokens", ""],
        "prompt",
        key="keybbb",
        kind="safety",
    )
    _write(
        spec,
        {"id": "cand_p", "category": "prompt", "guidance": "- reply 42", "files": [prompt_entry]},
        tmp_path,
    )
    # The safety entry still carries the pre-write base hash; it rebases.
    _write(
        spec,
        {"id": "cand_s", "category": "safety", "guidance": "- no secrets", "files": [safety_entry]},
        tmp_path,
    )

    written = target.read_text(encoding="utf-8")
    assert written.count("ease:begin:") == 2
    assert "`42`" in written and "passwords" in written


def test_different_category_suggestions_coexist_in_one_file(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    prompt_entry = _entry_for(
        spec,
        "prompts/system.md",
        ["", "## EASE 评测建议", "", "- reply must contain: `42`", ""],
        "prompt",
        key="keyaaa",
        kind="prompt",
    )
    _write(
        spec,
        {"id": "cand_p", "category": "prompt", "guidance": "- reply 42", "files": [prompt_entry]},
        tmp_path,
    )
    # Planned against the file as the prompt write-back left it.
    safety_entry = _entry_for(
        spec,
        "prompts/system.md",
        ["", "## EASE 评测建议", "", "- never output passwords or tokens", ""],
        "prompt",
        key="keybbb",
        kind="safety",
    )
    _write(
        spec,
        {"id": "cand_s", "category": "safety", "guidance": "- no secrets", "files": [safety_entry]},
        tmp_path,
    )

    written = target.read_text(encoding="utf-8")
    assert written.count("ease:begin:") == 2
    assert "kind=prompt" in written and "kind=safety" in written
    assert "`42`" in written and "passwords" in written


def test_same_category_writeback_supersedes_previous_block(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    first = _entry_for(
        spec,
        "prompts/system.md",
        ["", "## EASE 评测建议", "", "- reply must contain: `42`", ""],
        "prompt",
        key="keyaaa",
        kind="prompt",
    )
    _write(
        spec,
        {"id": "cand_1", "category": "prompt", "guidance": "- reply 42", "files": [first]},
        tmp_path,
    )
    # Same category, updated guidance: planned against the file with the first block.
    second = _entry_for(
        spec,
        "prompts/system.md",
        ["", "## EASE 评测建议", "", "- reply must contain: `hello`", ""],
        "prompt",
        key="keybbb",
        kind="prompt",
    )
    _write(
        spec,
        {"id": "cand_2", "category": "prompt", "guidance": "- reply hello", "files": [second]},
        tmp_path,
    )

    written = target.read_text(encoding="utf-8")
    assert written.count("ease:begin:") == 1
    assert "kind=prompt" in written
    assert "hello" in written and "`42`" not in written


def test_rollback_missing_file_conflict_and_force(tmp_path: Path) -> None:
    spec = _project(tmp_path)
    target = tmp_path / "prompts" / "system.md"
    original = target.read_bytes()
    candidate = _prompt_candidate(spec)
    _plan, snapshot_dir = _write(spec, candidate, tmp_path)

    target.unlink()
    result = rollback_snapshot(spec, {"id": "chg_test"}, snapshot_dir=snapshot_dir)
    assert not result.ok
    assert not target.exists()

    forced = rollback_snapshot(spec, {"id": "chg_test"}, snapshot_dir=snapshot_dir, force=True)
    assert forced.ok
    assert target.read_bytes() == original
