from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

from evolva.eval.scorers import ScoreCheck, ScorerContext, ScorerRegistry, build_default_registry

if TYPE_CHECKING:  # pragma: no cover - typing only
    from evolva.project.manifest import ProjectSpec

ScorerFn = Callable[[dict[str, Any], ScorerContext], Iterable[ScoreCheck]]

_HINT = (
    "检查 project.yaml 的 scorer_plugins：文件须位于项目根目录内、以 .py 结尾，"
    "并导出 SCORERS 字典或提供 register(registry) 函数。"
)


class ScorerPluginError(ValueError):
    """A declared scorer plugin failed validation or import (fail-closed)."""

    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint or _HINT


def load_scorer_plugins(spec: "ProjectSpec") -> tuple[ScorerRegistry, list[str]]:
    """Build the default registry, then layer manifest-declared project plugins on top.

    Plugins are explicitly configured via ``scorer_plugins`` in project.yaml and
    execute in-process: only load code you trust (same trust domain as managed
    process_http targets). Any import/registration failure raises
    :class:`ScorerPluginError` instead of silently skipping the plugin.
    """
    registry = build_default_registry()
    root = Path(spec.root).expanduser().resolve()
    loaded: list[str] = []
    for raw in list(getattr(spec, "scorer_plugins", None) or []):
        path = _resolve_plugin_path(root, str(raw))
        _register_module(registry, path)
        try:
            loaded.append(str(path.relative_to(root)))
        except ValueError:  # pragma: no cover - _resolve_plugin_path already guards this
            loaded.append(str(path))
    return registry, loaded


def _resolve_plugin_path(root: Path, raw: str) -> Path:
    text = str(raw).strip()
    if not text:
        raise ScorerPluginError("scorer plugin path is empty")
    rel = Path(text)
    if rel.is_absolute() or ".." in rel.parts:
        raise ScorerPluginError(f"scorer plugin path must be relative inside the project root: {text}")
    if rel.suffix.lower() != ".py":
        raise ScorerPluginError(f"scorer plugin must be a .py file: {text}")
    root_resolved = Path(root).expanduser().resolve()
    path = (root_resolved / rel).resolve()
    try:
        path.relative_to(root_resolved)
    except ValueError:
        raise ScorerPluginError(f"scorer plugin path escapes the project root: {text}") from None
    if not path.is_file():
        raise ScorerPluginError(f"scorer plugin not found: {text}")
    return path


def _import_plugin_module(path: Path) -> Any:
    module_name = f"ease_scorer_plugin_{uuid.uuid4().hex}"
    module_spec = importlib.util.spec_from_file_location(module_name, path)
    if module_spec is None or module_spec.loader is None:
        raise ScorerPluginError(f"cannot import scorer plugin: {path.name}")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_name] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - wrapped as plugin failure
        sys.modules.pop(module_name, None)
        raise ScorerPluginError(f"scorer plugin raised during import ({path.name}): {exc}") from exc
    return module


def _register_module(registry: ScorerRegistry, path: Path) -> None:
    module = _import_plugin_module(path)
    exported = getattr(module, "SCORERS", None)
    register = getattr(module, "register", None)
    if exported is None and register is None:
        raise ScorerPluginError(f"scorer plugin defines neither SCORERS nor register(registry): {path.name}")
    registered = 0
    if exported is not None:
        if not isinstance(exported, dict):
            raise ScorerPluginError(f"scorer plugin SCORERS must be a dict of name -> scorer: {path.name}")
        for name, scorer in exported.items():
            _register_scorer(registry, str(name), scorer, path)
            registered += 1
    if register is not None:
        if not callable(register):
            raise ScorerPluginError(f"scorer plugin register must be callable: {path.name}")
        before = dict(getattr(registry, "_scorers", {}))
        try:
            register(_GuardedRegistry(registry, path))
        except ScorerPluginError:
            raise
        except Exception as exc:  # noqa: BLE001 - wrapped as plugin failure
            raise ScorerPluginError(f"scorer plugin register() failed ({path.name}): {exc}") from exc
        after = dict(getattr(registry, "_scorers", {}))
        for name, scorer in before.items():
            if after.get(name) is not scorer:
                raise ScorerPluginError(
                    f"scorer plugin may not override or remove existing scorer '{name}': {path.name}"
                )
        registered += len(set(after) - set(before))
    if registered == 0:
        raise ScorerPluginError(f"scorer plugin registered no scorers: {path.name}")


class _GuardedRegistry:
    """Pass-through registry wrapper so register(registry) plugins get the same guards."""

    def __init__(self, inner: ScorerRegistry, path: Path) -> None:
        self._inner = inner
        self._path = path

    def register(self, name: str, scorer: ScorerFn) -> None:
        _register_scorer(self._inner, name, scorer, self._path)

    def names(self) -> list[str]:
        return self._inner.names()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


def _register_scorer(registry: ScorerRegistry, name: str, scorer: Any, path: Path) -> None:
    clean = str(name).strip()
    if not clean:
        raise ScorerPluginError(f"scorer plugin exports an empty scorer name: {path.name}")
    if not callable(scorer):
        raise ScorerPluginError(f"scorer plugin scorer '{clean}' is not callable: {path.name}")
    if clean in registry.names():
        raise ScorerPluginError(
            f"scorer '{clean}' is already registered (built-in or another plugin); "
            f"plugins may not override it: {path.name}"
        )
    registry.register(clean, scorer)
