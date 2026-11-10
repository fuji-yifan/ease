from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from evolva import compat
from evolva.project.diff import (
    BLOCK_BEGIN,
    BLOCK_END,
    LEGACY_BLOCK_BEGIN,
    LEGACY_BLOCK_END,
    upsert_guidance_block,
)
from evolva.project.discover import discover_project


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv(compat.HOME_ENV, raising=False)
    monkeypatch.delenv(compat.LEGACY_HOME_ENV, raising=False)
    return tmp_path


def _make_legacy(home: Path) -> Path:
    legacy = home / compat.LEGACY_HOME_DIR_NAME
    legacy.mkdir()
    (legacy / "env").write_text("EASE_TOKEN=demo\n", encoding="utf-8")
    note = legacy / "projects" / "demo" / "note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("keep", encoding="utf-8")
    connection = sqlite3.connect(legacy / compat.LEGACY_DB_NAME)
    try:
        connection.execute("create table projects (id text primary key)")
        connection.execute("insert into projects values ('p1')")
        connection.commit()
    finally:
        connection.close()
    return legacy


def test_env_compat_prefers_the_new_name(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("EASE_TEST_VALUE", raising=False)
    monkeypatch.delenv("AGENTCLINIC_TEST_VALUE", raising=False)
    assert compat.env_compat("EASE_TEST_VALUE", "AGENTCLINIC_TEST_VALUE", "fallback") == "fallback"
    monkeypatch.setenv("AGENTCLINIC_TEST_VALUE", "old")
    assert compat.env_compat("EASE_TEST_VALUE", "AGENTCLINIC_TEST_VALUE") == "old"
    monkeypatch.setenv("EASE_TEST_VALUE", "new")
    assert compat.env_compat("EASE_TEST_VALUE", "AGENTCLINIC_TEST_VALUE") == "new"


def test_resolve_home_priority(fake_home: Path, monkeypatch: pytest.MonkeyPatch):
    assert compat.resolve_home() == fake_home / compat.HOME_DIR_NAME

    monkeypatch.setenv(compat.LEGACY_HOME_ENV, str(fake_home / "legacy-env"))
    assert compat.resolve_home() == (fake_home / "legacy-env").resolve()

    monkeypatch.setenv(compat.HOME_ENV, str(fake_home / "ease-env"))
    assert compat.resolve_home() == (fake_home / "ease-env").resolve()
    assert compat.resolve_home(fake_home / "explicit") == (fake_home / "explicit").resolve()


def test_resolve_home_migrates_the_legacy_directory(fake_home: Path):
    legacy = _make_legacy(fake_home)

    home = compat.resolve_home()

    assert home == (fake_home / compat.HOME_DIR_NAME).resolve()
    assert (home / "env").read_text(encoding="utf-8") == "EASE_TOKEN=demo\n"
    assert (home / "projects" / "demo" / "note.txt").read_text(encoding="utf-8") == "keep"
    assert (home / compat.DB_NAME).is_file()
    # The legacy tree is only read, never removed.
    assert (legacy / compat.LEGACY_DB_NAME).is_file()


def test_migrate_legacy_home_is_idempotent_and_copies_sqlite(fake_home: Path):
    legacy = _make_legacy(fake_home)
    target = fake_home / compat.HOME_DIR_NAME

    assert compat.migrate_legacy_home(target) is True
    connection = sqlite3.connect(target / compat.DB_NAME)
    try:
        assert connection.execute("select id from projects").fetchall() == [("p1",)]
    finally:
        connection.close()
    assert (target / compat.LEGACY_DB_NAME).is_file()
    assert compat.migrate_legacy_home(target) is False
    assert (legacy / compat.LEGACY_DB_NAME).is_file()


def test_migrate_skips_non_default_targets(fake_home: Path):
    _make_legacy(fake_home)
    custom = fake_home / "custom"

    assert compat.migrate_legacy_home(custom) is False
    assert not custom.exists()


def test_resolve_db_path_prefers_ease_then_legacy(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()

    assert compat.resolve_db_path(home) == home / compat.DB_NAME
    (home / compat.LEGACY_DB_NAME).write_bytes(b"")
    assert compat.resolve_db_path(home) == home / compat.LEGACY_DB_NAME
    (home / compat.DB_NAME).write_bytes(b"")
    assert compat.resolve_db_path(home) == home / compat.DB_NAME

    explicit = tmp_path / "explicit.db"
    assert compat.resolve_db_path(home, explicit) == explicit.resolve()


def test_guidance_block_uses_ease_markers():
    updated = upsert_guidance_block("# Prompt\n", ["", "## EASE 评测建议", "", "- do better", ""])

    assert BLOCK_BEGIN in updated and BLOCK_END in updated
    assert LEGACY_BLOCK_BEGIN not in updated
    assert upsert_guidance_block(updated, ["- do better"]).count(BLOCK_BEGIN) == 1


def test_guidance_block_updates_legacy_markers_in_place():
    text = f"# Prompt\n\n{LEGACY_BLOCK_BEGIN}\n- old\n{LEGACY_BLOCK_END}\n"

    updated = upsert_guidance_block(text, ["- new"])

    assert updated.count(LEGACY_BLOCK_BEGIN) == 1
    assert BLOCK_BEGIN not in updated
    assert "- new" in updated
    assert "- old" not in updated


def test_ease_manifest_is_preferred_but_legacy_still_reads(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "ease.yaml").write_text("id: ease-project\nname: Ease\n", encoding="utf-8")
    (root / "agentclinic.yaml").write_text("id: legacy-project\nname: Legacy\n", encoding="utf-8")

    discovery = discover_project(root)
    assert discovery.existing_manifest is not None
    assert discovery.existing_manifest.name == "ease.yaml"
    assert discovery.manifest["id"] == "ease-project"

    legacy_only = tmp_path / "legacy-project"
    legacy_only.mkdir()
    (legacy_only / "agentclinic.yaml").write_text("id: legacy-only\n", encoding="utf-8")
    legacy = discover_project(legacy_only)
    assert legacy.existing_manifest is not None
    assert legacy.existing_manifest.name == "agentclinic.yaml"
