"""MiniMax Code 公开模型目录与 M4 地区推理档位。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any

import httpx
from astrbot.api import logger

from .endpoints import MATRIX_BASES

NAMED_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_DEFAULT_TTL = 300


@dataclass(frozen=True)
class EffortPolicy:
    options: tuple[str, ...]
    default: str

    def resolve(self, candidates: list[Any]) -> str:
        for raw in candidates:
            value = str(raw).strip().lower()
            if value == "default":
                return self.default
            if value in self.options:
                return value
        return self.default


# 桌面端 3.1.24 的国内站与国际站公开目录快照。
_OFFLINE_M4 = {
    "cn": EffortPolicy((*NAMED_EFFORTS, "default"), "default"),
    "global": EffortPolicy(NAMED_EFFORTS, "max"),
}


@dataclass(frozen=True)
class ModelCatalog:
    models: tuple[str, ...]
    m4: EffortPolicy
    ttl_seconds: int = _DEFAULT_TTL


def _parse_catalog(payload: Any, region: str) -> ModelCatalog | None:
    providers = payload.get("providers") if isinstance(payload, dict) else None
    if not isinstance(providers, list):
        return None
    config = next(
        (
            provider.get("config") for provider in providers
            if isinstance(provider, dict) and provider.get("providerId") == "minimax"
        ),
        None,
    )
    models = config.get("models") if isinstance(config, dict) else None
    if not isinstance(models, dict) or not models:
        return None

    order = config.get("model_order")
    if not isinstance(order, list) or not all(isinstance(m, str) for m in order):
        order = []
    model_ids = tuple(dict.fromkeys(m for m in [*order, *models] if m in models and m.strip()))
    if not model_ids:
        return None
    m4 = models.get("MiniMax-M4")
    policy = _OFFLINE_M4[region]
    if isinstance(m4, dict):
        options = m4.get("effort_options")
        if (
            isinstance(options, list)
            and options
            and all(isinstance(v, str) and v.strip() for v in options)
        ):
            efforts = tuple(v.strip() for v in options)
            raw_default = m4.get("default_effort")
            default = raw_default.strip() if isinstance(raw_default, str) else None
            if default not in efforts:
                default = efforts[len(efforts) // 2]
            policy = EffortPolicy(efforts, default)

    ttl = payload.get("ttlSeconds")
    if type(ttl) is not int or ttl <= 0:
        ttl = _DEFAULT_TTL
    return ModelCatalog(model_ids, policy, ttl)


async def fetch_model_catalog(region: str, transport: Any = None) -> ModelCatalog | None:
    """读取无需登录的公开目录；网络或响应异常时交由缓存使用地区快照。"""
    url = f"{MATRIX_BASES[region]}/mavis/api/v1/models"
    params = {"region": "en" if region == "global" else "cn", "buildEnv": "prod"}
    try:
        async with httpx.AsyncClient(timeout=10.0, transport=transport) as client:
            response = await client.get(
                url, params=params, headers={"Accept": "application/json"}
            )
        response.raise_for_status()
        return _parse_catalog(response.json(), region)
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug(f"[mmx] {region} 公开模型目录不可用：{type(exc).__name__}")
        return None


class RegionalCatalogCache:
    def __init__(self, offline_models: list[str]) -> None:
        self._offline_models = tuple(offline_models)
        self._entries: dict[str, tuple[float, ModelCatalog]] = {}
        self._locks = {region: asyncio.Lock() for region in MATRIX_BASES}

    async def get(
        self, region: str, fallback_models: Callable[[], Awaitable[list[str]]] | None = None
    ) -> ModelCatalog:
        async with self._locks[region]:
            cached = self._entries.get(region)
            if cached is not None and monotonic() < cached[0]:
                return cached[1]

            catalog = await fetch_model_catalog(region)
            if catalog is None:
                models = self._offline_models
                if fallback_models is not None:
                    try:
                        names = await fallback_models()
                        if names:
                            models = tuple(dict.fromkeys((*names, *self._offline_models)))
                    except Exception as exc:
                        logger.debug(f"[mmx] 备用模型列表不可用：{type(exc).__name__}")
                catalog = ModelCatalog(models, _OFFLINE_M4[region])
            self._entries[region] = monotonic() + catalog.ttl_seconds, catalog
            return catalog
