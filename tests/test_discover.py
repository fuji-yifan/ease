from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import os

from evolva.cli import init_cmd
from evolva.project.discover import (
    default_manifest_path,
    discover_project,
    resolve_input_path,
    write_manifest,
)
from evolva.web.app import create_app


def _node_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "smart-agent",
                "scripts": {"dev": "node index.js", "start": "node index.js"},
                "dependencies": {"next": "14.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (root / "index.js").write_text(
        "const app = require('next')();\n"
        "app.get('/healthz', (req, res) => res.send('ok'));\n"
        "fetch('http://localhost/v1/chat/completions');\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("PORT=4100\nOPENAI_API_KEY=sk-test\nOPENAI_MODEL=gpt-4o-mini\n", encoding="utf-8")
    prompts = root / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "system.md").write_text("You are a demo agent.\n", encoding="utf-8")
    return root


def _python_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'py-agent'\ndependencies = ['fastapi', 'uvicorn']\n", encoding="utf-8"
    )
    (root / "main.py").write_text("from fastapi import FastAPI\n\napp = FastAPI()\n", encoding="utf-8")
    return root


def test_discover_node_project(tmp_path: Path):
    root = _node_project(tmp_path / "smart-agent")
    discovery = discover_project(root)

    assert discovery.writable
    target = discovery.manifest["targets"]["managed"]
    assert target["type"] == "process_http"
    assert target["command"] == ["npm", "run", "dev"]
    assert target["port"] == 4100
    assert target["health_path"] == "/healthz"
    assert target["api_key_env"] == "OPENAI_API_KEY"
    assert target["model"] == "gpt-4o-mini"
    assert "OPENAI_API_KEY" in target["env_allowlist"]
    assert discovery.manifest["surfaces"]["prompt"] == ["prompts/system.md"]
    assert discovery.manifest["id"] == "smart-agent"
    assert any("Node 项目" in note for note in discovery.notes)
    assert discovery.to_dict()["writable"] is True


def test_discover_python_project(tmp_path: Path):
    root = _python_project(tmp_path / "py-agent")
    discovery = discover_project(root)

    assert discovery.writable
    target = discovery.manifest["targets"]["managed"]
    assert target["type"] == "process_http"
    assert target["command"][:4] == ["python3", "-m", "uvicorn", "main:app"]
    assert target["port"] == 8000
    assert any("Python 项目" in note for note in discovery.notes)
    assert any("OpenAI 兼容路由" in warning for warning in discovery.warnings)


def test_discover_uses_existing_manifest(tmp_path: Path):
    root = tmp_path / "existing"
    root.mkdir()
    manifest = root / "project.yaml"
    manifest.write_text(
        f"id: existing\nname: Existing\nroot: {root}\ntargets:\n  external:\n    type: http_openai\n    base_url: http://127.0.0.1:9000/v1\n",
        encoding="utf-8",
    )

    discovery = discover_project(root)

    assert discovery.existing_manifest == manifest
    assert discovery.manifest["id"] == "existing"
    assert discovery.manifest["targets"]["external"]["type"] == "http_openai"
    assert any("已有 manifest" in note for note in discovery.notes)


def test_windows_drive_path_is_translated(tmp_path: Path):
    if os.name == "nt":
        pytest.skip("Windows host keeps native paths")
    assert resolve_input_path(r"D:\frontend\低代码平台") == Path("/mnt/d/frontend/低代码平台")
    assert resolve_input_path("/mnt/d/frontend/低代码平台") == Path("/mnt/d/frontend/低代码平台")


def test_non_ascii_directory_gets_stable_slug(tmp_path: Path):
    root = _node_project(tmp_path / "低代码平台")
    discovery = discover_project(root)

    assert discovery.manifest["id"].startswith("project-")
    assert len(discovery.manifest["id"]) == len("project-") + 8


def test_detect_nest_health_route_with_prefix(tmp_path: Path):
    root = tmp_path / "nest-agent"
    (root / "src" / "modules" / "health").mkdir(parents=True)
    (root / "package.json").write_text(
        json.dumps({"scripts": {"dev": "nest start"}, "dependencies": {"@nestjs/core": "10.0.0"}}),
        encoding="utf-8",
    )
    (root / "src" / "main.ts").write_text("app.setGlobalPrefix('api/v1')\nawait app.listen(3002)\n", encoding="utf-8")
    (root / "src" / "modules" / "health" / "health.controller.ts").write_text(
        "import { Controller, Get } from '@nestjs/common'\n"
        "@Controller('agent')\n"
        "export class HealthController {\n"
        "  @Get('healthz')\n"
        "  check() { return { status: 'ok' } }\n"
        "}\n",
        encoding="utf-8",
    )

    discovery = discover_project(root)

    assert discovery.manifest["targets"]["managed"]["health_path"] == "/api/v1/agent/healthz"


def test_detects_custom_chat_route_and_suggests_http_json(tmp_path: Path):
    root = tmp_path / "nest-agent"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text(
        json.dumps({"scripts": {"dev": "nest start"}, "dependencies": {"@nestjs/core": "10.0.0"}}),
        encoding="utf-8",
    )
    (root / "src" / "main.ts").write_text("app.setGlobalPrefix('api/v1')\n", encoding="utf-8")
    (root / "src" / "hub.controller.ts").write_text(
        "import { Controller, Post } from '@nestjs/common'\n"
        "@Controller('agent')\n"
        "export class HubController {\n"
        "  @Post('chat')\n"
        "  chat() {}\n"
        "}\n",
        encoding="utf-8",
    )

    discovery = discover_project(root)

    assert any("/api/v1/agent/chat" in note for note in discovery.notes)
    assert any("http_json" in warning for warning in discovery.warnings)


def test_discover_unknown_project_is_not_writable(tmp_path: Path):
    root = tmp_path / "plain"
    root.mkdir()
    (root / "notes.txt").write_text("nothing to run\n", encoding="utf-8")

    discovery = discover_project(root)

    assert not discovery.writable
    assert discovery.warnings
    assert "未识别到可启动命令" in discovery.warnings[0]


def test_write_manifest_refuses_project_root(tmp_path: Path):
    root = _node_project(tmp_path / "smart-agent")
    discovery = discover_project(root)

    with pytest.raises(ValueError):
        write_manifest(discovery, root / "project.yaml")

    destination = write_manifest(discovery, tmp_path / "clinic" / "project.yaml")
    assert destination.is_file()
    assert not (root / "project.yaml").exists()
    assert default_manifest_path(discovery, tmp_path / "home") == tmp_path / "home" / "projects" / "smart-agent" / "project.yaml"


def test_init_cmd_writes_manifest_outside_project(tmp_path: Path, capsys):
    root = _node_project(tmp_path / "smart-agent")
    args = argparse.Namespace(project=root, out=None, home=tmp_path / "home", dry_run=False, force=False, json=False)

    assert init_cmd(args) == 0

    destination = tmp_path / "home" / "projects" / "smart-agent" / "project.yaml"
    assert destination.is_file()
    assert not (root / "project.yaml").exists()
    output = capsys.readouterr().out
    assert str(destination) in output
    assert "evolva run --project" in output


def test_register_project_from_directory_via_api(tmp_path: Path):
    root = _node_project(tmp_path / "smart-agent")
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)

    detected = client.post("/api/projects/detect", json={"path": str(root)}).json()["data"]
    assert detected["writable"] is True
    assert detected["manifest"]["id"] == "smart-agent"
    assert "targets:" in detected["yaml"]

    response = client.post("/api/projects", json={"path": str(root)})
    assert response.status_code == 201
    project = response.json()["data"]
    assert project["id"] == "smart-agent"
    assert project["root"] == str(root)
    assert project["targets"][0]["lifecycle"] == "managed"
    manifest_path = Path(project["manifest_path"])
    assert manifest_path == tmp_path / "home" / "projects" / "smart-agent" / "project.yaml"
    assert manifest_path.is_file()
    assert not (root / "project.yaml").exists()


def test_register_unsupported_directory_returns_error(tmp_path: Path):
    root = tmp_path / "plain"
    root.mkdir()
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)

    detected = client.post("/api/projects/detect", json={"path": str(root)}).json()["data"]
    assert detected["writable"] is False

    response = client.post("/api/projects", json={"path": str(root)})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
