from __future__ import annotations

import json
from pathlib import Path

import pytest

from evolva.config import AgentConfig
from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.eval.harness import EvalHarness
from evolva.eval.scorer_plugins import ScorerPluginError, load_scorer_plugins
from evolva.eval.scorers import ScorerContext, build_default_registry
from evolva.project.manifest import ProjectSpec

SCORERS_PLUGIN = """
from evolva.eval.scorers import ScoreCheck


def confirm_two_step(task, context):
    trace = context.trace or {}
    events = [event.get("name") for event in trace.get("events") or []]
    ok = events[:2] == ["confirm.requested", "confirm.received"]
    yield ScoreCheck("confirm_required", ok, "confirmation", evidence=str(events))


SCORERS = {"confirm_two_step": confirm_two_step}
"""

REGISTER_PLUGIN = """
from evolva.eval.scorers import ScoreCheck


def always_ok(task, context):
    yield ScoreCheck("always_ok", True, "quality")


def register(registry):
    registry.register("always_ok", always_ok)
"""


class _TraceTarget(TargetAdapter):
    kind = "fake"

    def __init__(self, trace: dict | None = None) -> None:
        self._trace = trace or {}

    def capabilities(self) -> Capabilities:
        return Capabilities()

    def run(self, request: RunRequest) -> Trajectory:
        return Trajectory(answer="done", trace=self._trace)


def _manifest(root: Path, extra: list[str] | None = None) -> ProjectSpec:
    manifest = root / "project.yaml"
    lines = [
        "id: plugin-demo",
        "name: Plugin Demo",
        f"root: {root}",
        "targets:",
        "  fake:",
        "    type: http_openai",
        "    base_url: http://127.0.0.1:1",
        "    model: echo",
    ]
    lines.extend(extra or [])
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ProjectSpec.from_file(manifest)


def test_manifest_parses_scorer_plugins_and_capabilities(tmp_path: Path):
    spec = _manifest(
        tmp_path,
        [
            "scorer_plugins:",
            "  - scorers/confirm.py",
            "capabilities:",
            "  agents:",
            "    - name: form-designer",
            "      scenarios: [form-builder]",
            "      tools: [form_create]",
            "  session: true",
        ],
    )
    assert spec.scorer_plugins == ["scorers/confirm.py"]
    assert spec.capabilities["session"] is True
    assert spec.capabilities["agents"][0]["name"] == "form-designer"


def test_manifest_rejects_scorer_plugins_that_are_not_a_list(tmp_path: Path):
    with pytest.raises(ValueError, match="scorer_plugins"):
        _manifest(tmp_path, ["scorer_plugins: scorers/confirm.py"])


def test_load_without_plugins_is_identical_to_default_registry(tmp_path: Path):
    spec = _manifest(tmp_path)
    registry, loaded = load_scorer_plugins(spec)
    assert registry.names() == build_default_registry().names()
    assert loaded == []


def test_scorers_dict_plugin_scores_through_harness(tmp_path: Path):
    (tmp_path / "scorers").mkdir()
    (tmp_path / "scorers" / "confirm.py").write_text(SCORERS_PLUGIN, encoding="utf-8")
    spec = _manifest(tmp_path, ["scorer_plugins:", "  - scorers/confirm.py"])
    registry, loaded = load_scorer_plugins(spec)
    assert loaded == ["scorers/confirm.py"]
    assert "confirm_two_step" in registry.names()

    passing = EvalHarness(
        AgentConfig(root=tmp_path),
        target=_TraceTarget({"events": [{"name": "confirm.requested"}, {"name": "confirm.received"}]}),
        scorer_registry=registry,
    )
    result = passing.run_task({"id": "t1", "input": "发布表单", "scorers": ["confirm_two_step"]})
    assert result.passed is True
    assert result.checks["confirm_required"] is True

    failing = EvalHarness(
        AgentConfig(root=tmp_path),
        target=_TraceTarget({"events": [{"name": "confirm.requested"}]}),
        scorer_registry=registry,
    )
    result = failing.run_task({"id": "t2", "input": "直接发布", "scorers": ["confirm_two_step"]})
    assert result.passed is False
    assert result.checks["confirm_required"] is False


def test_register_function_style_plugin(tmp_path: Path):
    (tmp_path / "register_plugin.py").write_text(REGISTER_PLUGIN, encoding="utf-8")
    spec = _manifest(tmp_path, ["scorer_plugins: [register_plugin.py]"])
    registry, loaded = load_scorer_plugins(spec)
    assert loaded == ["register_plugin.py"]
    checks = list(registry._scorers["always_ok"]({"id": "t"}, ScorerContext(root=tmp_path, answer="ok", tool_logs=[])))
    assert [check.name for check in checks] == ["always_ok"]


def test_plugin_cannot_override_builtin_scorer(tmp_path: Path):
    (tmp_path / "override.py").write_text(
        "from evolva.eval.scorers import ScoreCheck\n"
        "def fake(task, context):\n"
        "    yield ScoreCheck('fake', True)\n"
        "SCORERS = {'contains': fake}\n",
        encoding="utf-8",
    )
    spec = _manifest(tmp_path, ["scorer_plugins: [override.py]"])
    with pytest.raises(ScorerPluginError, match="already registered"):
        load_scorer_plugins(spec)


def test_register_style_cannot_override_builtin_scorer(tmp_path: Path):
    (tmp_path / "override_register.py").write_text(
        "def register(registry):\n"
        "    registry.register('contains', lambda task, context: [])\n",
        encoding="utf-8",
    )
    spec = _manifest(tmp_path, ["scorer_plugins: [override_register.py]"])
    with pytest.raises(ScorerPluginError, match="already registered"):
        load_scorer_plugins(spec)


def test_duplicate_scorer_names_across_plugins_fail_closed(tmp_path: Path):
    (tmp_path / "a.py").write_text(SCORERS_PLUGIN, encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "from evolva.eval.scorers import ScoreCheck\n"
        "def other(task, context):\n"
        "    yield ScoreCheck('other', True)\n"
        "SCORERS = {'confirm_two_step': other}\n",
        encoding="utf-8",
    )
    spec = _manifest(tmp_path, ["scorer_plugins: [a.py, b.py]"])
    with pytest.raises(ScorerPluginError, match="already registered"):
        load_scorer_plugins(spec)


@pytest.mark.parametrize(
    ("relative", "match"),
    [
        ("scorers/confirm.txt", "must be a .py file"),
        ("missing.py", "not found"),
    ],
)
def test_plugin_path_validation(tmp_path: Path, relative: str, match: str):
    spec = _manifest(tmp_path, ["scorer_plugins:", f"  - {relative}"])
    with pytest.raises(ScorerPluginError, match=match):
        load_scorer_plugins(spec)


def test_empty_plugin_path_is_rejected_even_when_set_programmatically(tmp_path: Path):
    spec = _manifest(tmp_path)
    spec.scorer_plugins = ["  "]
    with pytest.raises(ScorerPluginError, match="path is empty"):
        load_scorer_plugins(spec)


def test_plugin_path_must_stay_inside_root(tmp_path: Path):
    (tmp_path / "outside.py").write_text(SCORERS_PLUGIN, encoding="utf-8")
    spec = _manifest(tmp_path, ["scorer_plugins:", "  - ../outside.py"])
    with pytest.raises(ScorerPluginError, match="project root"):
        load_scorer_plugins(spec)

    absolute = _manifest(tmp_path)
    absolute.scorer_plugins = [str(tmp_path / "outside.py")]
    with pytest.raises(ScorerPluginError, match="project root"):
        load_scorer_plugins(absolute)


def test_plugin_symlink_escape_is_rejected(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escape.py").write_text(SCORERS_PLUGIN, encoding="utf-8")
    try:
        (root / "escape.py").symlink_to(outside / "escape.py")
    except OSError:  # pragma: no cover - filesystem without symlink support
        pytest.skip("symlinks not supported on this filesystem")
    spec = _manifest(root, ["scorer_plugins: [escape.py]"])
    with pytest.raises(ScorerPluginError, match="escapes"):
        load_scorer_plugins(spec)


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("def broken(:\n    pass\n", "raised during import"),
        ("VALUE = 1\n", "neither SCORERS nor register"),
        ("SCORERS = []\n", "must be a dict"),
        ("SCORERS = {'x': 'not-callable'}\n", "not callable"),
        ("SCORERS = {}\n", "registered no scorers"),
        ("register = 5\n", "register must be callable"),
        ("def register(registry):\n    pass\n", "registered no scorers"),
    ],
)
def test_broken_plugins_fail_closed(tmp_path: Path, content: str, match: str):
    (tmp_path / "broken.py").write_text(content, encoding="utf-8")
    spec = _manifest(tmp_path, ["scorer_plugins: [broken.py]"])
    with pytest.raises(ScorerPluginError, match=match):
        load_scorer_plugins(spec)


def test_plugin_error_carries_hint(tmp_path: Path):
    spec = _manifest(tmp_path, ["scorer_plugins: [missing.py]"])
    with pytest.raises(ScorerPluginError) as info:
        load_scorer_plugins(spec)
    assert "scorer_plugins" in info.value.hint


def test_registry_report_includes_plugin_check_metadata(tmp_path: Path):
    (tmp_path / "plugin.py").write_text(REGISTER_PLUGIN, encoding="utf-8")
    spec = _manifest(tmp_path)
    spec.scorer_plugins = ["plugin.py"]
    registry, _ = load_scorer_plugins(spec)
    report = registry.run(
        {"id": "t", "scorers": ["always_ok"]},
        ScorerContext(root=tmp_path, answer="ok", tool_logs=[]),
    )
    assert report.passed is True
    payload = report.to_dict()
    assert any(check["name"] == "always_ok" for check in payload["checks"])
    json.dumps(payload)  # serializable for reports/UI
