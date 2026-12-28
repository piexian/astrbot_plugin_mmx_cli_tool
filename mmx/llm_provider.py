"""MiniMax Code LLM Provider — 把 OAuth 账号接入 AstrBot 供应商体系。
复刻 MiniMax Code 的 Claude Messages 转发协议，按 AstrBot 对话稳定转写
Mavis 会话，并在最终出站边界按白名单重建请求头。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from copy import copy
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from anthropic import AsyncAnthropic, AuthenticationError
from astrbot.api import logger
from astrbot.core.provider.entities import ProviderMeta, ProviderType
from astrbot.core.provider.register import (
    provider_cls_map,
    provider_registry,
    register_provider_adapter,
)
from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic

from . import model_catalog
from .endpoints import MATRIX_BASES
from .errors import ErrorCategory, MiniMaxError

if TYPE_CHECKING:
    from astrbot.core.provider.entities import ProviderMetaData


#: 供应商实例 ID（WebUI 会话/Agent 设置中按此选择）
PROVIDER_ID = "mmx_minimax_code"
PROVIDER_TYPE = "minimax_code"
PROVIDER_SOURCE_ID = "mmx_minimax_code"
MANAGED_BY = "astrbot_plugin_mmx_cli_tool"
#: 注册顺序保留既有默认模型；在线列表使用公开目录自己的排序。
DEFAULT_CONTEXT_TOKENS = 512_000
MODEL_CONTEXT_TOKENS = {
    "MiniMax-M3.1-Flash": DEFAULT_CONTEXT_TOKENS,
    "MiniMax-M3": DEFAULT_CONTEXT_TOKENS,
    "MiniMax-M4": 400_000,
    "DeepSeek-Flash": 400_000,
}
DEFAULT_MODELS = list(MODEL_CONTEXT_TOKENS)
#: WebUI 提供商源表单展示的占位/提醒（实际请求由插件覆盖）
API_BASE_PLACEHOLDER = "由插件按登录区域自动注入（agent.minimax.cn / agent.minimax.io）"
API_KEY_NOTICE = "此处无需 API Key：令牌由插件 /mmx login 的 OAuth 登录态接管"

#: 官方客户端未配置 agent_id 时固定发送 main。
_AGENT_ID = "main"
MODELS = DEFAULT_MODELS

_EFFORT_LEVELS = ("default", *model_catalog.NAMED_EFFORTS)
_M4_MODEL = "minimax-m4"
_DEEPSEEK_FLASH_MODEL = "deepseek-flash"
_CATALOG_EFFORT_MODELS = frozenset({_M4_MODEL, _DEEPSEEK_FLASH_MODEL})
_EFFORT_MODEL = "minimax-m3.1-flash"
_SWITCH_MODEL = "minimax-m3"
LLM_PATH_PREFIX = "/mavis/api/v1/llm"
_TRANSPORT_HEADER_NAMES = frozenset(
    {"accept-encoding", "connection", "content-length", "host"}
)
_REQUEST_LOGIN_EPOCH: ContextVar[str] = ContextVar(
    "mmx_request_login_epoch", default=""
)
_REQUEST_SESSION_KEY: ContextVar[str] = ContextVar(
    "mmx_request_session_key", default=""
)


def stable_session_id(login_epoch: str, conversation_id: str) -> str:
    """把登录命名空间内的会话键映射为官方 mvs_ 会话 ID。"""
    seed = f"astrbot-mmx\0{login_epoch}\0{conversation_id}"
    b = bytearray(hashlib.sha256(seed.encode("utf-8")).digest()[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    return "mvs_" + b.hex()


def _new_session_key() -> str:
    return f"request:{secrets.token_hex(16)}"


def _session_key_from_call(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    session_key = (
        kwargs.get("conversation_id") or kwargs.get("umo") or kwargs.get("session_id")
    )
    # ProviderAnthropic 的第二个位置参数是 session_id。
    if not session_key and len(args) > 1:
        session_key = args[1]
    return str(session_key or _new_session_key())


def _timezone_offset_seconds() -> int:
    return int(time.localtime().tm_gmtoff)


#: 插件登录态的模块级晚绑定源（配置模式实例经此取 OAuth 令牌）
def _empty_token_getter() -> str:
    return ""


def _default_effort() -> str:
    return "default"


def _module_token() -> str:
    return _module_token_getter()


def _module_credentials() -> tuple[str, str]:
    if _module_credentials_getter is not None:
        return _module_credentials_getter()
    return _module_token(), ""


def _module_region() -> str:
    if _module_region_getter is not None:
        return _module_region_getter()
    return ""


def _module_effort() -> str:
    return _module_effort_getter()


async def _module_refresh() -> None:
    if _module_token_refresher is not None:
        await _module_token_refresher()


_module_token_getter: Callable[[], str] = _empty_token_getter
_module_token_refresher: Callable[[], Awaitable[None]] | None = None
_module_models_fetcher: Callable[[], Awaitable[list[str]]] | None = None
_module_credentials_getter: Callable[[], tuple[str, str]] | None = None
_module_region_getter: Callable[[], str] | None = None
_module_effort_getter: Callable[[], str] = _default_effort
_module_http_observer: Callable[..., Any] | None = None
_adapter_metadata: ProviderMetaData | None = None
_adapter_owner: object | None = None


def set_http_observer(observer: Callable[..., Any] | None) -> None:
    """绑定/解绑 MiniMax Code Provider 运行时 HTTP 日志观察器。"""
    global _module_http_observer
    _module_http_observer = observer


def clear_http_observer(observer: Callable[..., Any]) -> None:
    if _module_http_observer == observer:
        set_http_observer(None)

# WebUI 临时实例和聊天实例共享同一份地区目录。
_catalog_cache = model_catalog.RegionalCatalogCache(DEFAULT_MODELS)


def set_token_source(
    getter: Callable[[], str],
    refresher: Callable[[], Awaitable[None]] | None = None,
    models_fetcher: Callable[[], Awaitable[list[str]]] | None = None,
    credentials_getter: Callable[[], tuple[str, str]] | None = None,
    region_getter: Callable[[], str] | None = None,
    effort_getter: Callable[[], str] | None = None,
) -> None:
    """绑定配置模式实例的令牌、刷新、模型、登录会话、区域与工作台档位来源。"""
    global _module_token_getter, _module_token_refresher, _module_models_fetcher
    global _module_credentials_getter, _module_region_getter, _module_effort_getter
    _module_token_getter = getter
    _module_token_refresher = refresher
    _module_models_fetcher = models_fetcher
    _module_credentials_getter = credentials_getter
    _module_region_getter = region_getter
    _module_effort_getter = effort_getter or _default_effort


def clear_token_source(getter: Callable[[], str] | None = None) -> None:
    global _module_token_getter, _module_token_refresher
    global _module_models_fetcher, _catalog_cache
    global _module_credentials_getter, _module_region_getter, _module_effort_getter
    if getter is not None and _module_token_getter != getter:
        return
    _module_token_getter = _empty_token_getter
    _module_token_refresher = None
    _module_models_fetcher = None
    _module_credentials_getter = None
    _module_region_getter = None
    _module_effort_getter = _default_effort
    _catalog_cache = model_catalog.RegionalCatalogCache(DEFAULT_MODELS)


async def fetch_available_models(
    region: str = "cn", transport: Any | None = None
) -> list[str]:
    """返回公开目录的模型 ID；目录不可用时返回空列表。"""
    catalog = await model_catalog.fetch_model_catalog(
        region if region in MATRIX_BASES else "cn", transport
    )
    return list(catalog.models) if catalog else []


def register_provider_adapter_type(owner: object | None = None) -> None:
    """注册 minimax_code；同一个适配器类可由新插件实例接管。"""
    global _adapter_metadata, _adapter_owner
    meta = provider_cls_map.get(PROVIDER_TYPE)
    if meta is None:
        register_provider_adapter(
            PROVIDER_TYPE,
            "MiniMax Code 官方通道（OAuth 登录，消耗订阅额度与签到积分）",
            ProviderType.CHAT_COMPLETION,
            default_config_tmpl={
                "id": PROVIDER_SOURCE_ID,
                "type": PROVIDER_TYPE,
                "provider_type": "chat_completion",
                "provider": "minimax",
                "enable": True,
                "key": [API_KEY_NOTICE],
                "api_base": API_BASE_PLACEHOLDER,
                "timeout": 120,
            },
            provider_display_name="MiniMax Code",
        )(MiniMaxCodeProvider)
        meta = provider_cls_map[PROVIDER_TYPE]
    elif meta.cls_type is not MiniMaxCodeProvider:
        raise ValueError(f"供应商类型 {PROVIDER_TYPE} 已由其他适配器注册：{meta.cls_type}")

    if owner is not None or meta is not _adapter_metadata:
        _adapter_metadata, _adapter_owner = meta, owner


def owns_provider_adapter_type(owner: object) -> bool:
    meta = provider_cls_map.get(PROVIDER_TYPE)
    return (
        _adapter_owner is owner
        and meta is not None
        and meta is _adapter_metadata
        and meta.cls_type is MiniMaxCodeProvider
    )


def unregister_provider_adapter_type(owner: object | None = None) -> bool:
    """只移除本次取得的注册对象，保留宿主表里的替代项。"""
    global _adapter_metadata, _adapter_owner
    meta = _adapter_metadata
    if meta is None or _adapter_owner is not owner:
        return False
    _adapter_metadata = _adapter_owner = None
    if meta.cls_type is not MiniMaxCodeProvider:
        return False
    current = provider_cls_map.get(PROVIDER_TYPE) is meta
    if current:
        del provider_cls_map[PROVIDER_TYPE]
    provider_registry[:] = [item for item in provider_registry if item is not meta]
    return current


class MiniMaxCodeProvider(ProviderAnthropic):
    """以 OAuth 登录态调用 MiniMax Code，并按对话与登录隔离 Mavis 会话。"""

    _mmx_runtime_owner: object | None
    def __init__(
        self,
        provider_config: dict[str, Any] | None = None,
        provider_settings: dict[str, Any] | None = None,
        *,
        use_api_key: bool = False,
        region: str | None = None,
        token_getter: Callable[[], str] | None = None,
        auth_refresher: Callable[[], Awaitable[None]] | None = None,
        credentials_getter: Callable[[], tuple[str, str]] | None = None,
        region_getter: Callable[[], str] | None = None,
        effort_getter: Callable[[], str] | None = None,
    ) -> None:
        """支持插件直连与 AstrBot 配置模式构造。

        region 仅作兜底区域（默认 cn）；实际请求区域由 region_getter 跟随登录态。
        """
        provider_config = dict(provider_config or {})
        region = region if region in MATRIX_BASES else "cn"
        origin = MATRIX_BASES.get(region, MATRIX_BASES["cn"]).rstrip("/")
        provider_config.setdefault("id", PROVIDER_ID)
        provider_config["type"] = PROVIDER_TYPE
        provider_config.setdefault("enable", True)
        provider_config["api_base"] = f"{origin}{LLM_PATH_PREFIX}"
        provider_config.setdefault("model", DEFAULT_MODELS[0])
        provider_config.setdefault("timeout", 120.0)
        extra_body = provider_config.get("custom_extra_body")
        self._raw_extra_body = dict(extra_body) if isinstance(extra_body, dict) else {}
        super().__init__(
            provider_config, provider_settings or {}, use_api_key=use_api_key
        )
        self._configure_model_body(self._request_model({}))
        if token_getter is None:
            token_getter = _module_token
            if credentials_getter is None:
                credentials_getter = _module_credentials
        if auth_refresher is None:
            auth_refresher = _module_refresh
        self._token_getter = token_getter
        self._credentials_getter = credentials_getter
        self._fallback_login_epoch = secrets.token_hex(16)
        self._region = region
        self._region_getter = region_getter or _module_region
        self._auth_refresher = auth_refresher
        self._effort_getter = effort_getter or _module_effort

        http_client = self._create_http_client(provider_config)
        if http_client is None:
            from anthropic import _base_client as anthropic_base_client

            httpx_module = getattr(anthropic_base_client, "httpx", None) or getattr(
                anthropic_base_client, "httpx2"
            )
            http_client = httpx_module.AsyncClient(timeout=self.timeout)
        http_client.event_hooks.setdefault("request", []).append(
            self._rewrite_outgoing_headers
        )
        http_client.event_hooks.setdefault("response", []).append(
            self._observe_incoming_response
        )
        self.client = AsyncAnthropic(
            auth_token=self._token_getter() or "unset",
            timeout=self.timeout,
            base_url=self.base_url,
            default_headers={},
            http_client=http_client,
        )

    def _current_region(self) -> str:
        """当前请求区域：优先跟随登录态，未登录或非法时用兜底区域。"""
        try:
            region = str(self._region_getter() or "")
        except Exception:  # noqa: BLE001 - 取区域失败回退兜底区域
            region = ""
        return region if region in MATRIX_BASES else self._region

    # ---- 元数据与密钥 ----

    def meta(self) -> ProviderMeta:
        """返回当前实例的供应商 ID、模型和类型。"""
        return ProviderMeta(
            id=str(self.provider_config.get("id", PROVIDER_ID)),
            model=self.get_model(),
            type=PROVIDER_TYPE,
            provider_type=ProviderType.CHAT_COMPLETION,
        )

    async def get_models(self) -> list[str]:
        """按当前区域的公开目录顺序列出模型。"""
        catalog = await _catalog_cache.get(self._current_region(), _module_models_fetcher)
        return list(catalog.models)

    def get_current_key(self) -> str:
        return self._token_getter()

    def get_keys(self) -> list[str]:
        return [self.get_current_key()]

    def set_key(self, key: str) -> None:
        # OAuth 令牌由登录态管理，不支持外部改写
        return None

    # ---- 请求头与 401 重试 ----

    def _credentials(self) -> tuple[str, str]:
        if self._credentials_getter is not None:
            token, login_epoch = self._credentials_getter()
        else:
            token, login_epoch = self._token_getter(), ""
        return str(token or "").strip(), (
            str(login_epoch or "").strip() or self._fallback_login_epoch
        )

    def _dynamic_headers(
        self,
        session_key: str = "",
        credentials: tuple[str, str] | None = None,
    ) -> dict[str, str]:
        token, login_epoch = credentials or self._credentials()
        session_key = (
            session_key.strip() or _REQUEST_SESSION_KEY.get() or _new_session_key()
        )
        headers = {
            "User-Agent": "MiniMaxAgent",
            "X-Mavis-Session-Id": stable_session_id(login_epoch, session_key),
            "X-Mavis-Agent-Id": _AGENT_ID,
            "X-Mavis-Timezone-Offset": str(_timezone_offset_seconds()),
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def resolve_request_headers(self, **kwargs: Any) -> dict[str, str]:
        session_key = _REQUEST_SESSION_KEY.get() or _session_key_from_call((), kwargs)
        return self._dynamic_headers(session_key)

    async def _rewrite_outgoing_headers(self, request: Any) -> None:
        """在实际发送前提取会话并重建应用层请求头。"""
        token, login_epoch = self._credentials()
        region = self._current_region()
        bound_epoch = _REQUEST_LOGIN_EPOCH.get()
        if bound_epoch and bound_epoch != login_epoch:
            raise MiniMaxError(ErrorCategory.AUTH, "MiniMax 账号已切换，请重试")
        # 区域跟随登录态：按当前区域改写目标主机，保持路径与查询不变
        target = urlsplit(MATRIX_BASES[region])
        host = target.hostname or ""
        if host:
            request.url = request.url.copy_with(
                scheme=target.scheme or "https", host=host, port=target.port
            )
            request.headers["Host"] = target.netloc
        session_key = _REQUEST_SESSION_KEY.get() or request.extensions.get(
            "mmx_session_key", ""
        )
        if not session_key:
            session_key = request.headers.get("x-astrbot-conversation-id", "").strip()
        if not session_key:
            session_key = _new_session_key()
        request.extensions["mmx_session_key"] = session_key
        headers = self._dynamic_headers(
            session_key, credentials=(token, login_epoch)
        )
        try:
            payload = json.loads(request.content)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("stream") is True:
            headers["Accept"] = "text/event-stream"
        for name in list(request.headers.keys()):
            if name.casefold() not in _TRANSPORT_HEADER_NAMES:
                del request.headers[name]
        for name, value in headers.items():
            request.headers[name] = value
        request.extensions["mmx_started_at"] = time.perf_counter()
        if isinstance(payload, dict):
            request.extensions["mmx_model"] = str(payload.get("model") or "")
            request.extensions["mmx_stream"] = bool(payload.get("stream"))

    async def _observe_incoming_response(self, response: Any) -> None:
        """向插件运行时日志观察器上报本次 LLM HTTP 响应。"""
        observer = _module_http_observer
        if observer is None:
            return
        try:
            req = response.request
            started = req.extensions.get("mmx_started_at")
            latency_ms = (
                int((time.perf_counter() - started) * 1000)
                if isinstance(started, (int, float))
                else None
            )
            is_stream = bool(req.extensions.get("mmx_stream")) or "text/event-stream" in str(
                response.headers.get("content-type", "")
            ).lower()
            model = str(req.extensions.get("mmx_model") or self.get_model() or "")
            observer(
                client="llm_provider",
                method=str(req.method or "POST"),
                url=str(req.url),
                status_code=int(response.status_code),
                latency_ms=latency_ms,
                ok=bool(response.is_success),
                stream=is_stream,
                model=model,
                request_headers=req.headers,
                response_headers=response.headers,
                request_body=getattr(req, "content", None),
                request_content_type=str(req.headers.get("content-type", "")),
                response_body=None,
                response_content_type=str(response.headers.get("content-type", "")),
                error="" if response.is_success else f"HTTP {response.status_code}",
            )
        except Exception:  # noqa: BLE001 - 观测钩子不得影响正常 LLM 调用
            return

    async def _retry_on_auth_error(self) -> bool:
        """仅在同一次登录内刷新并重试一次。"""
        if self._auth_refresher is None:
            return False
        expected_epoch = _REQUEST_LOGIN_EPOCH.get()
        if expected_epoch and self._credentials()[1] != expected_epoch:
            return False
        try:
            await self._auth_refresher()
        except Exception:  # noqa: BLE001 - 刷新失败按不可重试处理
            return False
        token, login_epoch = self._credentials()
        return bool(token) and (
            not expected_epoch or login_epoch == expected_epoch
        )

    async def text_chat(self, *args: Any, **kwargs: Any):
        epoch_token = _REQUEST_LOGIN_EPOCH.set(self._credentials()[1])
        session_token = _REQUEST_SESSION_KEY.set(_session_key_from_call(args, kwargs))
        try:
            try:
                return await super().text_chat(*args, **kwargs)
            except Exception as exc:
                if not _is_auth_error(exc) or not await self._retry_on_auth_error():
                    raise
                return await super().text_chat(*args, **kwargs)
        finally:
            _REQUEST_SESSION_KEY.reset(session_token)
            _REQUEST_LOGIN_EPOCH.reset(epoch_token)

    async def text_chat_stream(self, *args: Any, **kwargs: Any):
        epoch_token = _REQUEST_LOGIN_EPOCH.set(self._credentials()[1])
        session_token = _REQUEST_SESSION_KEY.set(_session_key_from_call(args, kwargs))
        try:
            # 首个事件前鉴权失败可安全重试（请求尚未对用户产出内容）
            for _attempt in range(2):
                agen = super().text_chat_stream(*args, **kwargs)
                try:
                    first = await agen.__anext__()
                except StopAsyncIteration:
                    return
                except Exception as exc:
                    await agen.aclose()
                    if _is_auth_error(exc) and await self._retry_on_auth_error():
                        continue
                    raise
                yield first
                async for chunk in agen:
                    yield chunk
                return
        finally:
            _REQUEST_SESSION_KEY.reset(session_token)
            _REQUEST_LOGIN_EPOCH.reset(epoch_token)

    # ---- 模型请求参数 ----

    def _request_model(self, payloads: dict) -> str:
        model = (
            self._raw_extra_body.get("model") or payloads.get("model") or self.get_model()
        )
        return str(model).strip().lower()

    def _configure_model_body(self, model: str) -> None:
        """分离托管模型的推理字段，防止 SDK 在最后合并 extra_body 时覆盖它们。"""
        self._body_model = model
        extra = self._raw_extra_body.copy()
        self.provider_config["custom_extra_body"] = extra
        self._legacy_effort = ""
        self._explicit_output_config: dict[str, Any] | None = None
        self._explicit_thinking: dict[str, Any] | None = None
        if model not in _CATALOG_EFFORT_MODELS and model not in (_EFFORT_MODEL, _SWITCH_MODEL):
            return

        self._legacy_effort = str(extra.pop("reasoning_effort", "") or "").strip().lower()
        output = extra.pop("output_config", None)
        if isinstance(output, dict):
            self._explicit_output_config = output.copy()
        thinking = extra.pop("thinking", None)
        if isinstance(thinking, dict):
            self._explicit_thinking = thinking.copy()
        if model in _CATALOG_EFFORT_MODELS:
            return  # 合法档位随本次请求区域的公开目录变化。

        provider_id = self.provider_config.get("id")
        if self._legacy_effort:
            self._legacy_effort = self._validated_effort(
                self._legacy_effort, provider_id, model
            )
        if self._explicit_output_config and "effort" in self._explicit_output_config:
            self._explicit_output_config["effort"] = self._validated_effort(
                self._explicit_output_config["effort"], provider_id, model
            )

    async def _provider_for_request(self, payloads: dict) -> MiniMaxCodeProvider:
        model = self._request_model(payloads)
        provider = self
        if model != self._body_model:
            # 基类从实例读取 extra_body；单次切模型共享客户端，不改并发请求的配置。
            provider = copy(self)
            provider.provider_config = self.provider_config.copy()
            provider._configure_model_body(model)
        if model in _CATALOG_EFFORT_MODELS:
            region = self._current_region()
            catalog = await _catalog_cache.get(region, _module_models_fetcher)
            provider._apply_catalog_effort_policy(
                payloads, catalog.policy_for(model, region)
            )
        return provider

    def _apply_catalog_effort_policy(
        self, payloads: dict, policy: model_catalog.EffortPolicy
    ) -> None:
        payloads.pop("thinking", None)
        output = payloads.get("output_config")
        output = output if isinstance(output, dict) else {}
        configured = self._explicit_output_config or {}
        native = self.thinking_config
        explicit = (
            configured.get("effort"),
            output.get("effort"),
            native.get("effort") if isinstance(native, dict) else None,
            self._legacy_effort,
            payloads.pop("reasoning_effort", None),
        )
        candidates = [value for value in explicit if value not in (None, "")]
        effort = policy.resolve(candidates or [self._effort_getter()])
        payloads["output_config"] = {**output, **configured, "effort": effort}

    def _apply_thinking_config(self, payloads: dict) -> None:
        if self._body_model not in _CATALOG_EFFORT_MODELS:
            self._patch_m3_payloads(payloads)
            super()._apply_thinking_config(payloads)

    @staticmethod
    def _validated_effort(raw: Any, provider_id: Any, model: Any) -> str:
        """显式档位校验：合法返回归一化小写；非法告警并回退推荐档位 default。"""
        effort = str(raw or "").strip().lower()
        if effort in _EFFORT_LEVELS:
            return effort
        logger.warning(
            f"[mmx] Provider {provider_id} 模型 {model} 的推理档位类型无效"
            f"（{type(raw).__name__}），已回退 default"
        )
        return "default"

    def _resolve_effort(self) -> str:
        """M3.1 最终档位：显式 output_config > reasoning_effort 旧别名 > 工作台 > default。

        显式档位构造时已校验：非法值告警并固定 default，不向低优先级滑落。
        """
        if self._explicit_output_config is not None and (
            "effort" in self._explicit_output_config
        ):
            return self._explicit_output_config["effort"]
        if self._legacy_effort:
            return self._legacy_effort
        effort = str(self._effort_getter() or "").strip().lower()
        return effort if effort in _EFFORT_LEVELS else "default"

    def _patch_m3_payloads(self, payloads: dict) -> None:
        """保留 M3.1-Flash 的档位与 M3 的思考开关。"""
        model = self._body_model
        if model not in (_EFFORT_MODEL, _SWITCH_MODEL):
            return
        if model == _EFFORT_MODEL:
            if self.thinking_config:
                # 显式 anth_thinking_config：先恢复非冲突显式字段再交基类，
                # native thinking/effort 由基类应用并覆盖显式档位
                if self._explicit_output_config is not None:
                    payloads["output_config"] = dict(self._explicit_output_config)
                elif self._legacy_effort:
                    payloads["output_config"] = {"effort": self._legacy_effort}
                return
            payloads.pop("thinking", None)
            if self._explicit_thinking is not None:
                payloads["thinking"] = dict(self._explicit_thinking)
            output_config = (
                dict(self._explicit_output_config)
                if self._explicit_output_config is not None
                else {}
            )
            output_config["effort"] = self._resolve_effort()
            payloads["output_config"] = output_config
            return
        # M3：二值开关，不吃工作台档位，也不发送档位字段
        payloads.pop("output_config", None)
        if self.thinking_config:
            # 显式 anth_thinking_config：native thinking 交基类应用；
            # 显式 thinking/output_config 对 M3 均为冲突字段，不恢复
            return
        if self._explicit_thinking is not None:
            payloads["thinking"] = dict(self._explicit_thinking)
        elif not isinstance(payloads.get("thinking"), dict):
            payloads["thinking"] = {"type": "adaptive"}

    async def _query(self, payloads: dict, tools: Any, **kwargs: Any):
        provider = await self._provider_for_request(payloads)
        return await ProviderAnthropic._query(provider, payloads, tools, **kwargs)

    async def _query_stream(self, payloads: dict, tools: Any, **kwargs: Any):
        provider = await self._provider_for_request(payloads)
        async for chunk in ProviderAnthropic._query_stream(
            provider, payloads, tools, **kwargs
        ):
            yield chunk


def _is_auth_error(exc: BaseException) -> bool:
    """识别 anthropic SDK 的 401 AuthenticationError（含其子类）。"""
    return isinstance(exc, AuthenticationError)
