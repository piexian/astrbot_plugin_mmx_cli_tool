"""按请求模型分离 SDK 扩展字段并应用推理策略。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .model_catalog import EffortPolicy

NAMED_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_EFFORT_LEVELS = ("default", *NAMED_EFFORTS)
_CATALOG_MODELS = {"minimax-m4", "deepseek-flash"}
_FLASH = "minimax-m3.1-flash"
_SWITCH = "minimax-m3"


class ModelBody:
    def __init__(
        self, model: str, raw: dict[str, Any], provider_id: str, warn: Callable[[str], None]
    ) -> None:
        self.model = model
        self.uses_catalog = model in _CATALOG_MODELS
        self.extra = raw.copy()
        self.alias = ""
        self.output = self.thinking = None
        if not self.uses_catalog and model not in (_FLASH, _SWITCH):
            return

        self.alias = str(self.extra.pop("reasoning_effort", "") or "").strip().lower()
        output = self.extra.pop("output_config", None)
        thinking = self.extra.pop("thinking", None)
        self.output = output.copy() if isinstance(output, dict) else None
        self.thinking = thinking.copy() if isinstance(thinking, dict) else None
        if self.uses_catalog:
            return

        def validated(value: Any) -> str:
            effort = str(value or "").strip().lower()
            if effort in _EFFORT_LEVELS:
                return effort
            warn(
                f"[mmx] Provider {provider_id} 模型 {model} 的推理档位类型无效"
                f"（{type(value).__name__}），已回退 default"
            )
            return "default"

        if self.alias:
            self.alias = validated(self.alias)
        if self.output and "effort" in self.output:
            self.output["effort"] = validated(self.output["effort"])

    def apply_catalog(
        self, payload: dict, policy: EffortPolicy, native: dict | None, effort: Callable[[], str]
    ) -> None:
        payload.pop("thinking", None)
        output = payload.get("output_config")
        output = output if isinstance(output, dict) else {}
        configured = self.output or {}
        explicit = (
            configured.get("effort"), output.get("effort"),
            native.get("effort") if isinstance(native, dict) else None,
            self.alias, payload.pop("reasoning_effort", None),
        )
        candidates = [value for value in explicit if value not in (None, "")]
        level = policy.resolve(candidates or [effort()])
        payload["output_config"] = {**output, **configured, "effort": level}

    def apply_m3(self, payload: dict, native: bool, effort: Callable[[], str]) -> None:
        if self.model == _SWITCH:
            payload.pop("output_config", None)
            if not native:
                if self.thinking is not None:
                    payload["thinking"] = self.thinking.copy()
                elif not isinstance(payload.get("thinking"), dict):
                    payload["thinking"] = {"type": "adaptive"}
            return
        if self.model != _FLASH:
            return
        if native:
            # 显式宿主配置最后应用，先恢复不冲突的字段。
            if self.output is not None:
                payload["output_config"] = self.output.copy()
            elif self.alias:
                payload["output_config"] = {"effort": self.alias}
            return
        payload.pop("thinking", None)
        if self.thinking is not None:
            payload["thinking"] = self.thinking.copy()
        output = dict(self.output or {})
        if "effort" not in output:
            level = self.alias or str(effort() or "").strip().lower()
            output["effort"] = level if level in _EFFORT_LEVELS else "default"
        payload["output_config"] = output
