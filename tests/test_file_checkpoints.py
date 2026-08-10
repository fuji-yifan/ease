from __future__ import annotations

import stat

from evolva.agent.core import EvolvaAgent
from evolva.agent.file_checkpoints import FileCheckpointStore


def test_file_checkpoint_restores_existing_and_new_files(tmp_path) -> None:
    store = FileCheckpointStore(tmp_path / "checkpoints", tmp_path)
    existing = tmp_path / "existing.txt"
    created = tmp_path / "created.txt"
    existing.write_text("before", encoding="utf-8")

    store.record_before("run-1", existing)
    existing.write_text("after", encoding="utf-8")
    store.record_after("run-1", existing)
    store.record_before("run-1", created)
    created.write_text("new", encoding="utf-8")
    store.record_after("run-1", created)

    assert stat.S_IMODE((tmp_path / "checkpoints").stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path_for("run-1").stat().st_mode) == 0o600

    preview = store.preview("run-1")
    assert {item["path"] for item in preview["files"]} == {"existing.txt", "created.txt"}
    report = store.restore("run-1")
    assert report.ok
    assert existing.read_text(encoding="utf-8") == "before"
    assert not created.exists()


def test_file_checkpoint_refuses_divergence_unless_forced(tmp_path) -> None:
    store = FileCheckpointStore(tmp_path / "checkpoints", tmp_path)
    target = tmp_path / "code.py"
    target.write_text("v1", encoding="utf-8")
    store.record_before("run-2", target)
    target.write_text("v2", encoding="utf-8")
    store.record_after("run-2", target)
    target.write_text("v3-user-change", encoding="utf-8")

    blocked = store.restore("run-2")
    assert blocked.conflicts == ["code.py"]
    assert target.read_text(encoding="utf-8") == "v3-user-change"

    forced = store.restore("run-2", force=True)
    assert forced.restored == ["code.py"]
    assert target.read_text(encoding="utf-8") == "v1"


def test_file_checkpoint_preflights_all_files_before_restoring(tmp_path) -> None:
    store = FileCheckpointStore(tmp_path / "checkpoints", tmp_path)
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first-before", encoding="utf-8")
    second.write_text("second-before", encoding="utf-8")

    store.record_before("run-atomic", first)
    store.record_before("run-atomic", second)
    first.write_text("first-after", encoding="utf-8")
    second.write_text("second-after", encoding="utf-8")
    store.record_after("run-atomic", first)
    store.record_after("run-atomic", second)
    second.write_text("second-user-change", encoding="utf-8")

    report = store.restore("run-atomic")

    assert report.restored == []
    assert report.conflicts == ["second.txt"]
    assert first.read_text(encoding="utf-8") == "first-after"
    assert second.read_text(encoding="utf-8") == "second-user-change"


def test_file_checkpoint_rejects_escape_and_oversized_file(tmp_path) -> None:
    store = FileCheckpointStore(tmp_path / "checkpoints", tmp_path, max_file_bytes=3)
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    large = tmp_path / "large.txt"
    large.write_text("1234", encoding="utf-8")

    try:
        store.record_before("run", outside)
        raise AssertionError("path escape was accepted")
    except ValueError as exc:
        assert "escapes project root" in str(exc)

    try:
        store.record_before("run", large)
        raise AssertionError("oversized preimage was accepted")
    except ValueError as exc:
        assert "exceeds 3 bytes" in str(exc)


def test_file_checkpoint_hashes_large_postimage_without_loading_it_as_a_preimage(tmp_path) -> None:
    store = FileCheckpointStore(tmp_path / "checkpoints", tmp_path, max_file_bytes=3)
    target = tmp_path / "growing.txt"
    target.write_text("v1", encoding="utf-8")
    store.record_before("run-large-after", target)
    target.write_text("a much larger postimage", encoding="utf-8")

    store.record_after("run-large-after", target)
    report = store.restore("run-large-after")

    assert report.ok
    assert target.read_text(encoding="utf-8") == "v1"


def test_agent_governed_write_creates_rewind_checkpoint(temp_config) -> None:
    cfg = temp_config.__class__(
        **{
            **temp_config.__dict__,
            "sandbox_writable_roots": (temp_config.root,),
            "sandbox_snapshot_roots": (temp_config.root,),
        }
    )
    target = cfg.root / "tracked.txt"
    target.write_text("before", encoding="utf-8")
    agent = EvolvaAgent(cfg, assume_yes=True)
    run_id = agent.tracer.start("change tracked file")

    result = agent._call_tool("write_file", {"path": "tracked.txt", "content": "after"})
    agent.tracer.end("done")

    assert result.ok
    assert target.read_text(encoding="utf-8") == "after"
    assert agent.file_checkpoints.preview(run_id)["files"][0]["path"] == "tracked.txt"
    report = agent.rewind(run_id)
    assert report.ok
    assert target.read_text(encoding="utf-8") == "before"


def test_agent_reports_checkpoint_finalization_failure_without_hiding_completed_write(temp_config, monkeypatch) -> None:
    cfg = temp_config.__class__(
        **{
            **temp_config.__dict__,
            "sandbox_writable_roots": (temp_config.root,),
            "sandbox_snapshot_roots": (temp_config.root,),
        }
    )
    target = cfg.root / "checkpoint-warning.txt"
    target.write_text("before", encoding="utf-8")
    agent = EvolvaAgent(cfg, assume_yes=True)
    run_id = agent.tracer.start("checkpoint warning")

    def fail_after(*_args, **_kwargs):
        raise OSError("checkpoint disk unavailable")

    monkeypatch.setattr(agent.file_checkpoints, "record_after", fail_after)
    result = agent._call_tool("write_file", {"path": target.name, "content": "after"})
    agent.tracer.end("done")

    assert result.ok
    assert target.read_text(encoding="utf-8") == "after"
    assert "write completed" in result.output
    assert "checkpoint disk unavailable" in result.output
    assert any(event["kind"] == "file_checkpoint_error" for event in agent.tracer.load(run_id)["events"])
