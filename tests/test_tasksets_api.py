from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from evolva.web.app import create_app


def _project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "prompts").mkdir(exist_ok=True)
    (root / "prompts" / "system.md").write_text("# Demo Agent\n\nUse tools carefully.\n", encoding="utf-8")
    manifest = root / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: taskset-demo",
                "name: Taskset Demo",
                f"root: {root}",
                "targets:",
                "  echo:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:9/v1",
                "    model: echo",
                "surfaces:",
                "  prompt:",
                "    - prompts/*.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest


def _setup(tmp_path: Path) -> tuple[TestClient, str]:
    manifest = _project(tmp_path / "project")
    client = TestClient(create_app(db_path=tmp_path / "state.db", clinic_home=tmp_path / "home"))
    created = client.post("/api/projects", json={"path": str(manifest)})
    assert created.status_code == 201, created.text
    return client, created.json()["data"]["id"]


def _jsonl(*inputs: str) -> str:
    rows = [{"id": f"t{index}", "input": text} for index, text in enumerate(inputs)]
    return "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"


def _save(client: TestClient, project_id: str, name: str, content: str, *, overwrite: bool = False):
    return client.post(
        f"/api/projects/{project_id}/tasksets/save",
        json={"name": name, "content": content, "overwrite": overwrite},
    )


def _entry(path: Path, timestamp: int) -> None:
    os.utime(path, (timestamp, timestamp))


def test_list_tasksets_empty_and_after_saves(tmp_path: Path) -> None:
    client, project_id = _setup(tmp_path)

    empty = client.get(f"/api/projects/{project_id}/tasksets")
    assert empty.status_code == 200
    assert empty.json()["data"]["tasksets"] == []
    assert empty.json()["data"]["directory"].endswith(str(Path(project_id) / "tasksets"))

    first = _save(client, project_id, "alpha.jsonl", _jsonl("one", "two"))
    second = _save(client, project_id, "beta.jsonl", _jsonl("three"))
    assert first.status_code == second.status_code == 200
    _entry(Path(first.json()["data"]["path"]), 1_700_000_000)
    _entry(Path(second.json()["data"]["path"]), 1_700_000_100)

    listing = client.get(f"/api/projects/{project_id}/tasksets").json()["data"]
    assert [item["name"] for item in listing["tasksets"]] == ["beta.jsonl", "alpha.jsonl"]
    alpha = listing["tasksets"][1]
    assert alpha["path"] == first.json()["data"]["path"]
    assert alpha["count"] == 2
    assert alpha["size_bytes"] > 0
    assert alpha["updated_at"].endswith("Z")

    (Path(listing["directory"]) / "notes.txt").write_text("ignored\n", encoding="utf-8")
    (Path(listing["directory"]) / "nested.jsonl").mkdir()
    after = client.get(f"/api/projects/{project_id}/tasksets").json()["data"]["tasksets"]
    assert [item["name"] for item in after] == ["beta.jsonl", "alpha.jsonl"]


def test_save_refuses_duplicate_unless_overwrite(tmp_path: Path) -> None:
    client, project_id = _setup(tmp_path)
    assert _save(client, project_id, "alpha.jsonl", _jsonl("one")).status_code == 200

    duplicate = _save(client, project_id, "alpha.jsonl", _jsonl("one", "two"))
    assert duplicate.status_code == 400
    assert duplicate.json()["error"]["code"] == "INVALID_ARGUMENT"

    overwritten = _save(client, project_id, "alpha.jsonl", _jsonl("one", "two", "three"), overwrite=True)
    assert overwritten.status_code == 200
    assert overwritten.json()["data"]["count"] == 3

    listing = client.get(f"/api/projects/{project_id}/tasksets").json()["data"]["tasksets"]
    assert len(listing) == 1
    assert listing[0]["count"] == 3


def test_rename_taskset_and_conflicts(tmp_path: Path) -> None:
    client, project_id = _setup(tmp_path)
    _save(client, project_id, "alpha.jsonl", _jsonl("one"))
    _save(client, project_id, "beta.jsonl", _jsonl("two"))

    renamed = client.patch(
        f"/api/projects/{project_id}/tasksets/alpha.jsonl",
        json={"new_name": "gamma.jsonl"},
    )
    assert renamed.status_code == 200, renamed.text
    data = renamed.json()["data"]
    assert data["name"] == "gamma.jsonl"
    assert data["old_name"] == "alpha.jsonl"
    assert Path(data["path"]).is_file()

    listing = client.get(f"/api/projects/{project_id}/tasksets").json()["data"]["tasksets"]
    assert sorted(item["name"] for item in listing) == ["beta.jsonl", "gamma.jsonl"]

    conflict = client.patch(
        f"/api/projects/{project_id}/tasksets/gamma.jsonl",
        json={"new_name": "beta.jsonl"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "TASKSET_EXISTS"

    invalid = client.patch(
        f"/api/projects/{project_id}/tasksets/gamma.jsonl",
        json={"new_name": "../escape.jsonl"},
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "INVALID_ARGUMENT"

    missing = client.patch(
        f"/api/projects/{project_id}/tasksets/missing.jsonl",
        json={"new_name": "other.jsonl"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TASKSET_NOT_FOUND"


def test_delete_taskset_keeps_run_path(tmp_path: Path) -> None:
    client, project_id = _setup(tmp_path)
    saved = _save(client, project_id, "alpha.jsonl", _jsonl("one")).json()["data"]
    taskset_path = saved["path"]

    project = client.get(f"/api/projects/{project_id}").json()["data"]
    store = client.app.state.store
    run = store.create_run(
        project_id=project_id,
        target_id=project["targets"][0]["id"],
        taskset_path=taskset_path,
    )

    deleted = client.delete(f"/api/projects/{project_id}/tasksets/alpha.jsonl")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] == "alpha.jsonl"
    assert not Path(taskset_path).exists()
    assert client.get(f"/api/projects/{project_id}/tasksets").json()["data"]["tasksets"] == []

    again = client.delete(f"/api/projects/{project_id}/tasksets/alpha.jsonl")
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "TASKSET_NOT_FOUND"
    assert store.get_run(run["id"])["taskset_path"] == taskset_path


def test_invalid_names_and_unknown_project(tmp_path: Path) -> None:
    client, project_id = _setup(tmp_path)

    for bad in ("../escape.jsonl", "a/b.jsonl", ".jsonl", "-dash.jsonl", "x" * 70 + ".jsonl"):
        saved = _save(client, project_id, bad, _jsonl("one"))
        assert saved.status_code == 400, bad
        assert saved.json()["error"]["code"] == "INVALID_ARGUMENT"

    _save(client, project_id, "alpha.jsonl", _jsonl("one"))
    bad_rename = client.patch(
        f"/api/projects/{project_id}/tasksets/alpha.jsonl",
        json={"new_name": "bad name.jsonl"},
    )
    assert bad_rename.status_code == 400

    for name in (".jsonl", "-dash.jsonl"):
        deleted = client.delete(f"/api/projects/{project_id}/tasksets/{name}")
        assert deleted.status_code == 400
        assert deleted.json()["error"]["code"] == "INVALID_ARGUMENT"

    for method, url, payload in (
        ("get", "/api/projects/nope/tasksets", None),
        ("patch", "/api/projects/nope/tasksets/alpha.jsonl", {"new_name": "b.jsonl"}),
        ("delete", "/api/projects/nope/tasksets/alpha.jsonl", None),
    ):
        response = getattr(client, method)(url, **({"json": payload} if payload else {}))
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "PROJECT_NOT_FOUND"


def test_symlinked_taskset_is_hidden_and_rejected(tmp_path: Path) -> None:
    client, project_id = _setup(tmp_path)
    _save(client, project_id, "alpha.jsonl", _jsonl("one"))
    directory = Path(client.get(f"/api/projects/{project_id}/tasksets").json()["data"]["directory"])
    outside = tmp_path / "outside.jsonl"
    outside.write_text(_jsonl("secret"), encoding="utf-8")
    link = directory / "link.jsonl"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")

    listing = client.get(f"/api/projects/{project_id}/tasksets").json()["data"]["tasksets"]
    assert [item["name"] for item in listing] == ["alpha.jsonl"]

    deleted = client.delete(f"/api/projects/{project_id}/tasksets/link.jsonl")
    assert deleted.status_code == 403
    assert deleted.json()["error"]["code"] == "WRITE_DENIED"
    assert outside.is_file()
