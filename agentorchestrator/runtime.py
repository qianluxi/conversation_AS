from __future__ import annotations

from typing import Any

from .adapters import build_adapters
from .adapters.base import AdapterError
from .adapters.opencode import OpenCodeAdapter
from .config import AppConfig, OpencodeSettings, PermissionSettings


def apply_opencode_overrides(adapters: dict[str, Any], spec: str | None,
                             directory: str | None,
                             agent: str | None = None,
                             external_dirs: list[str] | None = None) -> None:
    updates: dict[str, Any] = {}
    if spec and "/" in spec:
        provider_id, model_id = spec.split("/", 1)
        if provider_id and model_id:
            updates.update(provider_id=provider_id, model_id=model_id)
    if directory:
        updates["directory"] = directory
    if agent:
        updates["agent"] = agent
    if not updates and not external_dirs:
        return
    for adapter in adapters.values():
        if getattr(adapter, "kind", "") == "opencode":
            adapter_updates = dict(updates)
            if external_dirs:
                configured = getattr(adapter.settings, "external_directory_allow", [])
                adapter_updates["external_directory_allow"] = list(dict.fromkeys(
                    [*configured, *external_dirs]
                ))
            adapter.settings = adapter.settings.model_copy(update=adapter_updates)


def apply_workbuddy_overrides(adapters: dict[str, Any], model: str | None) -> None:
    if not model:
        return
    for adapter in adapters.values():
        if getattr(adapter, "kind", "") != "workbuddy_ipc":
            continue
        settings = getattr(adapter, "settings", None)
        if settings is not None and hasattr(settings, "model"):
            adapter.settings = settings.model_copy(update={"model": model})


def attach_discussant(adapters: dict[str, Any], worker: str) -> str | None:
    """为 OpenCode worker 创建只读讨论会话适配器。"""
    adapter = adapters.get(worker)
    if not getattr(adapter, "supports_read_only_sessions", False):
        return None
    name = f"{worker}_discuss"
    settings = adapter.settings.model_copy(update={"agent": "plan"})
    clone = OpenCodeAdapter(name, settings)
    clone.autonomy_profile = getattr(adapter, "autonomy_profile", "workspace")
    clone.question_policy = getattr(adapter, "question_policy", "recommended")
    adapters[name] = clone
    return name


def apply_question_policy(adapters: dict[str, Any], policy: str) -> None:
    for adapter in adapters.values():
        if getattr(adapter, "kind", "") == "opencode":
            adapter.question_policy = policy


def apply_autonomy(adapters: dict[str, Any], profile: str) -> None:
    policies = {
        "supervised": PermissionSettings(
            allow=["read"], ask=["write", "test", "network", "execute"],
            deny=["delete", "install"],
        ),
        "workspace": PermissionSettings(
            allow=["read", "write", "test", "execute"],
            ask=["network", "install"], deny=["delete"],
        ),
        "full": PermissionSettings(
            allow=["read", "write", "test", "execute", "network", "install"],
            deny=[],
        ),
    }
    policy = policies.get(profile, policies["workspace"])
    for adapter in adapters.values():
        if getattr(adapter, "kind", "") == "opencode":
            adapter.autonomy_profile = profile if profile in policies else "workspace"
        settings = getattr(adapter, "settings", None)
        if settings is not None and hasattr(settings, "permissions"):
            adapter.settings = settings.model_copy(update={"permissions": policy})


def build_run_adapters(config: AppConfig,
                       run_metadata: dict[str, Any] | None = None,
                       workflow: dict[str, Any] | None = None) -> dict[str, Any]:
    metadata = dict(run_metadata or {})
    flow = dict(workflow or {})
    worker = metadata.get("worker") or flow.get("worker")
    discussion = bool(
        metadata.get("discussion")
        or (flow.get("discussion") or {}).get("enabled")
    )
    if discussion:
        if not worker:
            raise AdapterError("无法重建原讨论 Agent：缺少 worker 信息")
        if not isinstance(config.agents.get(str(worker)), OpencodeSettings):
            raise AdapterError(
                f"无法重建原讨论 Agent：worker={worker} 不是 OpenCode"
            )

    adapters = build_adapters(config)
    workspace = (
        metadata.get("workspace")
        or metadata.get("opencode_directory")
        or flow.get("workspace")
    )
    apply_opencode_overrides(
        adapters,
        metadata.get("opencode_model"),
        workspace,
        metadata.get("opencode_agent"),
        list(metadata.get("external_directory_allow") or []),
    )
    apply_workbuddy_overrides(adapters, metadata.get("workbuddy_model"))
    apply_autonomy(adapters, metadata.get("autonomy_profile") or "workspace")
    apply_question_policy(adapters, metadata.get("question_policy") or "recommended")

    if discussion:
        actual = attach_discussant(adapters, str(worker))
        expected = metadata.get("discussant") or f"{worker}_discuss"
        if not actual or actual != expected:
            raise AdapterError(
                f"无法重建原讨论 Agent：期望 {expected}，实际 {actual or '未创建'}"
            )
    return adapters
