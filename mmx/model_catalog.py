"""MiniMax Code 模型目录与各地区的模型推理档位。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

import httpx
from astrbot.api import logger

from .endpoints import MATRIX_BASES
from .llm_payload import NAMED_EFFORTS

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


# 桌面端 3.1.26 的国内站与国际站公开目录快照。
_DEFAULT_OFFLINE_POLICY = EffortPolicy((*NAMED_EFFORTS, "default"), "default")
_OFFLINE_POLICIES: dict[str, dict[str, EffortPolicy]] = {
    "cn": {
        "minimax-m4": EffortPolicy((*NAMED_EFFORTS, "default"), "default"),
        "deepseek-flash": EffortPolicy((*NAMED_EFFORTS, "default"), "default"),
    },
    "global": {
        "minimax-m4": EffortPolicy(NAMED_EFFORTS, "max"),
        "deepseek-flash": EffortPolicy((*NAMED_EFFORTS, "default"), "default"),
    },
}


def _offline_policies(region: str) -> dict[str, EffortPolicy]:
    return _OFFLINE_POLICIES.get(region, _OFFLINE_POLICIES["cn"])


@dataclass(frozen=True)
class ModelCatalog:
    models: tuple[str, ...]
    m4: EffortPolicy
    ttl_seconds: int = _DEFAULT_TTL
    policies: dict[str, EffortPolicy] = field(default_factory=dict)

    def policy_for(self, model: str, region: str = "cn") -> EffortPolicy:
        key = str(model).strip().lower()
        if key in self.policies:
            return self.policies[key]
        if key == "minimax-m4":
            return self.m4
        return _offline_policies(region).get(key, _DEFAULT_OFFLINE_POLICY)


def _parse_effort_policy(entry: Any) -> EffortPolicy | None:
    if not isinstance(entry, dict):
        return None
    options = entry.get("effort_options")
    if not (
        isinstance(options, list)
        and options
        and all(isinstance(v, str) and v.strip() for v in options)
    ):
        return None
    efforts = tuple(v.strip() for v in options)
    raw_default = entry.get("default_effort")
    default = raw_default.strip() if isinstance(raw_default, str) else None
    if default is None or default not in efforts:
        default = efforts[len(efforts) // 2]
    return EffortPolicy(efforts, default)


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
    if not isinstance(config, dict):
        return None
    models = config.get("models")
    if not isinstance(models, dict) or not models:
        return None

    catalog_models = {
        model_id: entry
        for model_id, entry in models.items()
        if isinstance(model_id, str) and model_id.strip()
    }
    if not catalog_models:
        return None

    enabled_models = {
        model_id: entry
        for model_id, entry in catalog_models.items()
        if not (isinstance(entry, dict) and entry.get("enabled") is False)
    }

    order = config.get("model_order")
    if not isinstance(order, list) or not all(isinstance(m, str) for m in order):
        order = []
    model_ids = tuple(
        dict.fromkeys(m for m in [*order, *enabled_models] if m in enabled_models)
    )

    policies = dict(_offline_policies(region))
    for model_id, entry in enabled_models.items():
        parsed = _parse_effort_policy(entry)
        if parsed is not None:
            policies[model_id.strip().lower()] = parsed

    ttl = payload.get("ttlSeconds")
    if type(ttl) is not int or ttl <= 0:
        ttl = _DEFAULT_TTL
    return ModelCatalog(model_ids, policies["minimax-m4"], ttl, policies=policies)


async def fetch_model_catalog(
    region: str, transport: Any = None, *, access_token: str = ""
) -> ModelCatalog | None:
    """优先读取登录账号的目录，鉴权被拒时再匿名查询一次。"""
    url = f"{MATRIX_BASES[region]}/mavis/api/v1/models"
    params = {"region": "en" if region == "global" else "cn", "buildEnv": "prod"}
    auth = {"Authorization": f"Bearer {access_token}"} if access_token else {}

    try:
        async with httpx.AsyncClient(
            timeout=10.0, transport=transport, headers={"Accept": "application/json"}
        ) as client:
            response = await client.get(url, params=params, headers=auth)
            if access_token and response.status_code in (401, 403):
                logger.debug(f"[mmx] {region} 模型目录返回 {response.status_code}，改用匿名查询")
                response = await client.get(url, params=params)
        response.raise_for_status()
        return _parse_catalog(response.json(), region)
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug(f"[mmx] {region} 模型目录不可用：{type(exc).__name__}")
        return None


@dataclass(frozen=True)
class _CatalogEntry:
    token_digest: bytes
    expires_at: float
    catalog: ModelCatalog


class RegionalCatalogCache:
    def __init__(self, offline_models: list[str]) -> None:
        self._offline_models = tuple(offline_models)
        self._entries: dict[str, _CatalogEntry] = {}
        self._locks = {region: asyncio.Lock() for region in MATRIX_BASES}

    async def get(
        self,
        region: str,
        fallback_models: Callable[[], Awaitable[list[str]]] | None = None,
        *,
        access_token: str = "",
    ) -> ModelCatalog:
        # 每个地区只保留最近一次查询，令牌变化后不复用旧账号或匿名目录。
        token_digest = hashlib.sha256(access_token.encode()).digest()
        async with self._locks[region]:
            cached = self._entries.get(region)
            if (
                cached is not None
                and cached.token_digest == token_digest
                and monotonic() < cached.expires_at
            ):
                return cached.catalog

            catalog = await fetch_model_catalog(region, access_token=access_token)
            if catalog is None:
                models = self._offline_models
                if fallback_models is not None:
                    try:
                        names = await fallback_models()
                        if names:
                            models = tuple(dict.fromkeys((*names, *self._offline_models)))
                    except Exception as exc:
                        logger.debug(f"[mmx] 备用模型列表不可用：{type(exc).__name__}")
                offline = _offline_policies(region)
                catalog = ModelCatalog(models, offline["minimax-m4"], policies=dict(offline))
            self._entries[region] = _CatalogEntry(
                token_digest, monotonic() + catalog.ttl_seconds, catalog
            )
            return catalog
