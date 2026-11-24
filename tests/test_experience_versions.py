from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from evolva.web.app import create_app


def _manifest(tmp_path: Path) -> Path:
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: exp-version-demo",
                "name: Exp Version Demo",
                f"root: {tmp_path}",
                "targets:",
                "  seed:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:1/v1",
                "    model: echo",
            ]
        ),
        encoding="utf-8",
    )
    return manifest


def _make_client(tmp_path: Path) -> tuple[TestClient, dict]:
    manifest = _manifest(tmp_path)
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    project = client.post("/api/projects", json={"path": str(manifest)}).json()["data"]
    return client, project


def _create_exp(client: TestClient, project: dict, *, title: str = "经验A", lesson: str = "教训x", tags: list[str] | None = None) -> dict:
    resp = client.post(
        "/api/experience",
        json={
            "project_id": project["id"],
            "title": title,
            "lesson": lesson,
            "tags": tags or ["a"],
            "confidence": 0.6,
            "applicability": "适用条件X",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


def test_create_records_v1_and_versions_list(tmp_path: Path) -> None:
    client, project = _make_client(tmp_path)
    item = _create_exp(client, project, title="标题A", lesson="教训A")

    resp = client.get(f"/api/experience/{item['id']}/versions")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["version_count"] == 1
    assert len(data["versions"]) == 1
    version = data["versions"][0]
    assert version["version"] == 1
    assert version["source"] == "create"
    assert version["source_label"] == "创建"
    assert version["is_current"] is True


def test_update_bumps_only_on_real_change(tmp_path: Path) -> None:
    client, project = _make_client(tmp_path)
    item = _create_exp(client, project)

    # No-op update: content identical -> no new version
    client.patch(f"/api/experience/{item['id']}", json={"title": "经验A", "tags": ["a"]})
    data = client.get(f"/api/experience/{item['id']}/versions").json()["data"]
    assert data["version_count"] == 1

    # Real change -> version 2
    resp = client.patch(f"/api/experience/{item['id']}", json={"title": "经验A改", "confidence": 0.8})
    assert resp.status_code == 200
    data = client.get(f"/api/experience/{item['id']}/versions").json()["data"]
    assert data["version_count"] == 2
    latest = data["versions"][0]
    assert latest["version"] == 2
    assert latest["source"] == "update"
    assert latest["is_current"] is True
    assert data["versions"][1]["is_current"] is False


def test_restore_appends_restore_version_and_rewrites_content(tmp_path: Path) -> None:
    client, project = _make_client(tmp_path)
    item = _create_exp(client, project, title="原标题", lesson="原教训")

    client.patch(f"/api/experience/{item['id']}", json={"title": "改后标题"})
    # v1 restores original title
    data = client.get(f"/api/experience/{item['id']}/versions").json()["data"]
    v1_id = data["versions"][1]["id"]

    detail = client.get(f"/api/experience/{item['id']}/versions/{v1_id}").json()["data"]
    assert detail["version"] == 1
    assert detail["content"]["title"] == "原标题"
    assert detail["source_label"] == "创建"

    resp = client.post(f"/api/experience/{item['id']}/restore", json={"version_id": v1_id})
    assert resp.status_code == 200, resp.text
    restored = resp.json()["data"]
    assert restored["title"] == "原标题"

    data = client.get(f"/api/experience/{item['id']}/versions").json()["data"]
    assert data["version_count"] == 3
    assert data["versions"][0]["source"] == "restore"
    assert data["versions"][0]["is_current"] is True
    assert data["versions"][0]["version"] == 3


def test_compare_single_field_and_current_to_current(tmp_path: Path) -> None:
    client, project = _make_client(tmp_path)
    item = _create_exp(client, project, title="标题A", lesson="教训A")
    client.patch(f"/api/experience/{item['id']}", json={"title": "标题B"})

    data = client.get(f"/api/experience/{item['id']}/versions").json()["data"]
    v1_id = data["versions"][1]["id"]

    resp = client.get(f"/api/experience/{item['id']}/versions/compare", params={"from": "current", "to": v1_id})
    assert resp.status_code == 200, resp.text
    result = resp.json()["data"]
    assert set(result["summary"]["changed_fields"]) == {"title"}
    assert result["from"]["version"] is None  # current side
    assert result["to"]["version"] == 1
    assert result["fields"][0]["label"] == "标题"
    assert result["fields"][0]["from"] == "标题B"
    assert result["fields"][0]["to"] == "标题A"
    assert result["unified"]  # line-level diff present

    same = client.get(f"/api/experience/{item['id']}/versions/compare", params={"from": "current", "to": "current"}).json()["data"]
    assert same["summary"]["changed_fields"] == []
    assert same["unified"] == ""


def test_merge_records_merge_version(tmp_path: Path) -> None:
    client, project = _make_client(tmp_path)
    first = _create_exp(client, project, title="来源", lesson="来源教训", tags=["src"])
    second = _create_exp(client, project, title="目标", lesson="目标教训", tags=["dst"])

    resp = client.post(f"/api/experience/{first['id']}/merge", json={"target_id": second["id"]})
    assert resp.status_code == 200, resp.text
    merged = resp.json()["data"]

    # second (target) survives and now tags/lesson are merged
    assert merged["lesson"] == "目标教训\n来源教训"
    assert set(merged["tags"]) == {"dst", "src"}

    data = client.get(f"/api/experience/{second['id']}/versions").json()["data"]
    assert data["version_count"] == 2  # create + merge
    assert data["versions"][0]["source"] == "merge"
    assert data["versions"][0]["version"] == 2


def test_versions_404s(tmp_path: Path) -> None:
    client, project = _make_client(tmp_path)
    item = _create_exp(client, project)

    assert client.get("/api/experience/999999/versions").status_code == 404
    assert client.get(f"/api/experience/{item['id']}/versions/not-found").status_code == 404
    assert client.post(f"/api/experience/{item['id']}/restore", json={"version_id": "xv_nope"}).status_code == 404

    # restore a version that belongs to another experience -> 404 (cross-project leakage guard)
    other = _create_exp(client, project, title="其他")
    other_data = client.get(f"/api/experience/{other['id']}/versions").json()["data"]
    resp = client.post(f"/api/experience/{item['id']}/restore", json={"version_id": other_data["versions"][0]["id"]})
    assert resp.status_code == 404