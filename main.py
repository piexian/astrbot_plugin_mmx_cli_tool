"""MiniMax 多模态工具 — AstrBot 插件入口。

提供 LLM 工具和指令，覆盖 MiniMax 图片/视频生成、语音合成与转写、联网搜索、视觉理解和额度查询。

"""

from __future__ import annotations

import asyncio
import html
import json
import re
import time as _time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import cast

import httpx

from astrbot.api import AstrBotConfig, FunctionTool, logger, star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import service_contract
from astrbot.core.message import components as Comp
from astrbot.core.message.components import Record, Video
from astrbot.core.resource_settings import tool_ref
from astrbot.core.utils.active_event_registry import active_event_registry

from astrbot.api.util import SessionController, session_waiter
from .mmx import MiniMaxClient
from .mmx.llm_provider import (
    API_BASE_PLACEHOLDER,
    API_KEY_NOTICE,
    MANAGED_BY,
    MODEL_CONTEXT_TOKENS,
    PROVIDER_ID,
    PROVIDER_SOURCE_ID,
    PROVIDER_TYPE,
    MiniMaxCodeProvider,
    clear_token_source,
    owns_provider_adapter_type,
    register_provider_adapter_type,
    set_token_source,
    unregister_provider_adapter_type,
)
from .mmx.plugin_service import MiniMaxService
from .service_protocol import MiniMaxProtocol
from .mmx.apis.image import ImageAPI
from .mmx.apis.video import VideoAPI
from .mmx.apis.search import SearchAPI
from .mmx.apis.vision import VisionAPI
from .mmx.apis.quota import QuotaAPI
from .mmx.apis.speech import SpeechAPI
from .mmx.apis.transcription import SpeechToTextAPI, TranscriptionOptions
from .mmx.transcription import TranscriptionService
from .tools.transcription_tools import transcribe_event
from .mmx.files import FileAPI
from .mmx.matrix import LOGIN_HINT, MatrixAPI
from .mmx.account import MiniMaxCodeAccount
from .mmx.media_transfer import MatrixMediaClient, MediaTransferError
from .mmx.oauth import ApiKeyStore, OAuthClient, OAuthError, OAuthToken, TokenStore
from .mmx.websites import WebsiteAPI
from .mmx.web_api import EFFORT_LEVELS, MCodeWebAPI
from .mmx.vision_input import extract_image_input, extract_image_inputs
from .mmx.direct_command_args import (
    DirectCommandError,
    MusicCommandArgs,
    VideoCommandArgs,
    parse_file_command,
    parse_image_command,
    parse_image_search_command,
    parse_music_command,
    parse_speech_command,
    parse_transcription_command,
    parse_video_command,
)
from .mmx.endpoints import REGIONS
from .mmx.errors import ErrorCategory, MiniMaxError, friendly_message
from .mmx.keypool import KeyPool, unique_keys
from .mmx.lifecycle import cancel_tasks
from .mmx.quota_usage import (
    format_quota_reset_time,
    format_quota_usage,
    is_video_quota_model,
    normalize_model_quota,
    normalize_quota_models,
    quota_window_label,
)
from .mmx.utils import (
    get_shared_temp_dir,
    resolve_existing_data_path,
    resolve_image,
)
from .tools import (
    GenerateImageTool,
    GenerateVideoTool,
    QueryVideoTaskTool,
    WaitVideoTaskTool,
    DownloadVideoTool,
    WebSearchTool,
    DescribeImageTool,
    CheckQuotaTool,
    SpeechSynthesizeTool,
    SpeechTranscribeTool,
    ListVoicesTool,
    UploadFileTool,
    ListFilesTool,
    DeleteFileTool,
    SearchImagesTool,
    ImageReverseSearchTool,
    GenerateMusicTool,
    GenerateSoundEffectTool,
    WebsiteReadTool,
    WebsiteDomainTool,
    WebsiteRenameTool,
    WebsiteTrafficTool,
    WebsiteLifecycleTool,
)
from .tools.image_reverse_tools import format_reverse_results
from .tools.image_search_tools import search_and_download
from .tools.video_tools import wait_and_download_video

service_contract("minimax")(MiniMaxProtocol)


#: 刷新令牌被服务端明确拒绝的错误码（仅这些才清除本地登录态）
_REFRESH_FATAL_CODES = {
    "invalid_grant",
    "invalid_token",
    "access_denied",
    "unauthorized_client",
}

#: ProviderManager 上的热重载标记：terminate 打点、initialize 消费（不写入用户配置）
_PROVIDER_HOT_FLAG = "_mmx_cli_tool_provider_hot"


def _clean_display_text(value: object, *, limit: int | None = None) -> str:
    text = str(value or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit is not None and len(text) > limit:
        return text[:limit].rstrip()
    return text


def _extract_vision_text(result: dict) -> str:
    for key in ("content", "description", "text"):
        text = _clean_display_text(result.get(key))
        if text:
            return text

    choices = result.get("choices", [])
    if choices:
        message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
        text = _clean_display_text(message.get("content"))
        if text:
            return text

    data = result.get("data")
    if isinstance(data, dict):
        for key in ("content", "description", "text"):
            text = _clean_display_text(data.get(key))
            if text:
                return text

    return _clean_display_text(result, limit=2000)


def _file_size_text(value: object) -> str:
    try:
        size = int(cast(str | int | float, value))
    except (TypeError, ValueError):
        return "未知大小"
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _file_payload(result: dict) -> dict:
    item = result.get("file")
    return item if isinstance(item, dict) else result


def _format_quota_window(label: str, window: dict, *, is_video: bool = False) -> str:
    text = f"{label}: {format_quota_usage(window, is_video=is_video)}"
    if window.get("unlimited") or window.get("unavailable"):
        return text
    reset = format_quota_reset_time(window.get("remains_time"))
    if reset:
        text += "（即将重置）" if reset == "即将" else f"（{reset}后重置）"
    return text


def _format_model_quota_windows(model: dict) -> tuple[str, str]:
    current, weekly = model["current"], model["weekly"]
    is_video = is_video_quota_model(model["model"])
    return (
        _format_quota_window(quota_window_label(current), current, is_video=is_video),
        _format_quota_window("周额度", weekly, is_video=is_video),
    )


def _format_account_balance(result: dict) -> list[str]:
    """格式化账户余额（sk-api- Key 的 query_balance 响应，对齐 mmx-cli 展示）。"""
    fields = [
        ("可用余额", "available_amount"),
        ("现金", "cash_balance"),
        ("代金券", "voucher_balance"),
        ("信用额度", "credit_balance"),
        ("欠费", "owed_amount"),
    ]
    lines = ["账户余额:"]
    for label, key in fields:
        value = result.get(key)
        lines.append(f"  {label}: {value if value is not None else '未知'}")
    if result.get("balance_alert_switch") is not None:
        alert = "开" if result.get("balance_alert_switch") else "关"
        lines.append(f"  余额提醒: {alert}")
    return lines


def _command_tail(event: AstrMessageEvent, fallback: str = "") -> str:
    """取 /mmx <子指令> 之后的完整文本：普通 str 参数只能拿到首个词。"""
    parts = event.message_str.strip().split(maxsplit=2)
    return (parts[2] if len(parts) > 2 else "").strip() or fallback.strip()


@filter.command_group("mmx")
def mmx_group() -> None:
    """MiniMax 多模态工具指令组"""


class _WebChatMusicRecord(Record):
    file: str = cast(str, ...)  # Pydantic 用省略号声明必填字段。

    async def convert_to_file_path(self) -> str:
        """让 WebChat 历史直接保存已下载的 MP3 或 WAV，无需转码。"""
        return self.file


class Main(star.Star):
    """MiniMax multi-modal plugin — image, video, speech, search, vision, quota."""

    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context)

        # 读取配置
        self._config = config
        raw_keys = config.get("api_key", [])
        keys = unique_keys(
            [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
        )
        region = str(config.get("region", "cn"))
        base_url_override = str(config.get("base_url", "")).strip() or None
        timeout = float(config.get("timeout", 300))
        effort = str(config.get("thinking_effort", "default")).strip().lower()
        self._thinking_effort = effort if effort in EFFORT_LEVELS else "default"
        self._video_poll_interval = int(config.get("video_poll_interval", 5))
        self._video_timeout = int(config.get("video_timeout", 600))
        self._default_image_model = str(config.get("default_image_model", "")).strip()
        self._default_speech_model = str(config.get("default_speech_model", "")).strip()
        self._default_speech_voice = str(config.get("default_speech_voice", "")).strip()

        self._plugin_data_dir = star.StarTools.get_data_dir("astrbot_plugin_mmx_cli_tool")

        # 缓存目录：生成的媒体文件只作中转，统一放 AstrBot 临时目录，无需自行清理
        self._cache_dir = Path(get_shared_temp_dir())
        # 是否允许 LLM 工具/直接指令读取 AstrBot 临时目录（可在配置中收紧）
        self._allow_temp_dir_reads = bool(config.get("allow_astrbot_temp_dir", True))
        self._extra_dirs = [str(self._cache_dir)] if self._allow_temp_dir_reads else []

        # 创建客户端 — 支持单 Key 和多 Key 池两种模式
        if not keys:
            logger.warning(
                "[mmx] api_key 未配置：/mmx login 登录账号后会自动获取 API Key，"
                "在此之前插件无法调用开放平台 API"
            )
            self._key_pool = None
            client_kwargs: dict = {
                "api_key": "",
                "base_url": base_url_override,
                "region": region,
                "timeout": timeout,
            }
        elif len(keys) > 1:
            self._key_pool = KeyPool(keys, region)
            logger.info(f"[mmx] 多 Key 模式已启用，共 {len(keys)} 个 Key")
            client_kwargs = {
                "key_getter": self._key_pool.get_key,
                "pool_error_handler": self._on_pool_error,
                "base_url": base_url_override,
                "region": region,
                "timeout": timeout,
            }
        else:
            self._key_pool = None
            client_kwargs = {
                "api_key": keys[0],
                "base_url": base_url_override,
                "region": region,
                "timeout": timeout,
            }

        self._client = MiniMaxClient(**client_kwargs)
        # 登录获取 Key 后按登录区域切换地址；登出或获取失败时回到这里记录的默认地址
        self._base_url_override = base_url_override
        self._default_base_url = self._client.base_url

        # OAuth 账号登录与 Matrix MCP 底座（搜图/以图搜图/音乐音效）
        self._region = region
        self._static_keys = keys
        self._oauth = OAuthClient()
        self._token_store = TokenStore(self._plugin_data_dir / "auth.json")
        self._api_key_store = ApiKeyStore(self._plugin_data_dir / "open_api_key.json")
        self._matrix = MatrixAPI(
            self._client, self._matrix_credentials, self._refresh_matrix_token
        )
        self._matrix_media = MatrixMediaClient(self._matrix)
        self._login_sessions: set[str] = set()
        self._login_generation = 0
        self._refresh_lock = asyncio.Lock()

        # MiniMax Code 账户（签到/积分/余量）与 LLM Provider
        self._account = MiniMaxCodeAccount(
            self._client, self._matrix_credentials, self._refresh_matrix_token
        )
        self._llm_provider = None
        self._llm_provider_login_epoch = ""
        self._llm_provider_region = ""
        self._auto_signin_task: asyncio.Task | None = None
        self._key_quota_task: asyncio.Task | None = None
        self._started = False
        self._auto_signin_enabled = bool(config.get("auto_signin", False))
        self._signin_claimed_day = ""
        self._provider_source_warning = ""
        # 提供商源状态：managed / user_managed / conflict / disabled（未判定为空）
        self._provider_source_state = ""
        self._provider_source_save_pending = False
        self._auto_create_provider_source = bool(
            config.get("auto_create_provider_source", True)
        )
        # 以图搜图工具实例（LLM 与直接指令共用）
        self._reverse_image_tool = ImageReverseSearchTool(
            self._matrix,
            self._matrix_media,
            str(self._plugin_data_dir),
            extra_allowed_dirs=self._extra_dirs,
        )

        self._image = ImageAPI(
            self._client,
            self._matrix,
            self._matrix_login,
            self._default_image_model,
            data_dir=str(self._plugin_data_dir),
            extra_allowed_dirs=self._extra_dirs,
        )
        self._video = VideoAPI(
            self._client,
            default_model=str(config.get("default_video_model", "")).strip(),
            default_sef_model=str(config.get("default_video_sef_model", "")).strip(),
            default_subject_model=str(config.get("default_video_subject_model", "")).strip(),
        )
        self._search = SearchAPI(self._client)
        self._vision = VisionAPI(self._client)
        self._quota = QuotaAPI(self._client)
        self._speech = SpeechAPI(self._client)
        self._files = FileAPI(self._client)
        self._websites = WebsiteAPI(
            self._client, self._website_credentials, self._refresh_matrix_token
        )
        self._transcription = TranscriptionService(
            SpeechToTextAPI(self._client),
            str(self._plugin_data_dir),
            str(self._cache_dir),
            extra_allowed_dirs=self._extra_dirs,
            default_model=str(
                config.get("default_transcription_model", "asr-1.0")
            ).strip(),
        )

        # 插件数据目录路径（字符串）
        _data_dir = str(self._plugin_data_dir)
        _cache_dir = str(self._cache_dir)
        # AstrBot 临时目录：聊天图片下载后存放于此，允许 LLM 工具读取
        _extra_dirs = self._extra_dirs

        self._service = MiniMaxService(self, configured=bool(keys))
        self._terminate_task: asyncio.Task | None = None
        self._web_api: MCodeWebAPI | None = None

        # 注册 LLM 工具
        media_operation = self._service._media_operation
        self._tools = [
            GenerateImageTool(
                self._image,
                cache_dir=_cache_dir,
                operation=media_operation,
            ),
            GenerateVideoTool(
                self._video,
                self._video_poll_interval,
                self._video_timeout,
                data_dir=_data_dir,
                cache_dir=_cache_dir,
                extra_allowed_dirs=_extra_dirs,
                operation=media_operation,
            ),
            QueryVideoTaskTool(self._video),
            WaitVideoTaskTool(
                self._video, self._video_poll_interval, self._video_timeout, _cache_dir,
                operation=media_operation,
            ),
            DownloadVideoTool(self._video, _data_dir, cache_dir=_cache_dir),
            WebSearchTool(self._search),
            DescribeImageTool(self._vision, _data_dir, extra_allowed_dirs=_extra_dirs),
            CheckQuotaTool(self._quota, keys),
            SpeechSynthesizeTool(
                self._speech,
                _data_dir,
                self._default_speech_model,
                default_voice=self._default_speech_voice,
                cache_dir=_cache_dir,
            ),
            ListVoicesTool(self._speech),
            SpeechTranscribeTool(self._transcription),
            UploadFileTool(self._files, _data_dir, extra_allowed_dirs=_extra_dirs),
            ListFilesTool(self._files),
            DeleteFileTool(self._files),
            SearchImagesTool(self._matrix, self._matrix_media, _cache_dir),
            self._reverse_image_tool,
            GenerateMusicTool(self._matrix, self._matrix_media, _cache_dir, operation=media_operation),
            GenerateSoundEffectTool(self._matrix, self._matrix_media, _cache_dir, operation=media_operation),
            WebsiteReadTool(self._websites),
            WebsiteDomainTool(self._websites),
            WebsiteRenameTool(self._websites),
            WebsiteTrafficTool(self._websites),
            WebsiteLifecycleTool(self._websites),
        ]
        context.add_llm_tools(*self._tools)
        self._background_tools = {t.name: t for t in self._tools if t.is_background_task}

    @filter.on_using_llm_tool()
    async def mark_background_media(
        self, event: AstrMessageEvent, tool: FunctionTool, tool_args: dict | None
    ) -> None:
        """按资源归属为宿主选中的权限包装补回后台标志。"""
        original = self._background_tools.get(tool.name)
        if original is None or tool is original:
            return
        ref = tool_ref(tool)
        if ref.source == "plugin" and ref.name == tool.name and ref == tool_ref(original):
            # 同一事件按序复用权限包装，每次都按本次参数设置模式。
            tool.is_background_task = not (
                isinstance(original, GenerateVideoTool) and (tool_args or {}).get("noWait") is True
            )

    async def initialize(self) -> None:
        self._service._check_closed()
        async with AsyncExitStack() as rollback:
            rollback.push_async_callback(self.terminate)
            # 先按登录账号补全 API Key，就绪状态才能反映真实可用性
            await self._sync_login_key()
            self._service._check_closed()
            self._ensure_token_login_epoch()
            register_provider_adapter_type(self)
            logger.info("[mmx] 已注册 MiniMax Code 供应商适配器")
            set_token_source(
                self._provider_token,
                self._provider_refresh,
                credentials_getter=self._provider_credentials,
                catalog_credentials_getter=self._matrix_oauth_credentials,
                region_getter=self._provider_region,
                effort_getter=self._provider_effort,
            )
            self._web_api = MCodeWebAPI(self)
            self._web_api.register()
            await self._sync_provider_source()
            self._service._check_closed()
            if not owns_provider_adapter_type(self):
                raise ValueError(f"供应商类型 {PROVIDER_TYPE} 已被其他实例接管")
            self.context.service.provide((MiniMaxProtocol, self._service))
            if self._auto_signin_enabled:
                self._auto_signin_task = asyncio.create_task(self._auto_signin_loop())
            self._started = True
            self._ensure_key_quota_task()
            self._service._initialize()
            rollback.pop_all()

    async def terminate(self) -> None:
        if self._terminate_task is None:
            self._service._begin_close()
            self._started = False
            if owns_provider_adapter_type(self):
                # 在最后一个模型退出实例表前标记热重载，供并行启动的新实例恢复配置。
                setattr(self.context.provider_manager, _PROVIDER_HOT_FLAG, True)
            self._terminate_task = asyncio.create_task(self._terminate())
        await asyncio.shield(self._terminate_task)

    async def _terminate(self) -> None:
        async with AsyncExitStack() as cleanup:
            cleanup.callback(self._service._finish_close)
            cleanup.push_async_callback(self._client.close)
            cleanup.push_async_callback(self._matrix_media.close)
            cleanup.push_async_callback(self._oauth.close)
            cleanup.push_async_callback(self._stop_integrations)
            if self._web_api is not None:
                cleanup.push_async_callback(self._web_api.close)
            await self._service._drain()

    async def _stop_integrations(self) -> None:
        await cancel_tasks(self._auto_signin_task, self._key_quota_task)
        self._auto_signin_task = self._key_quota_task = None
        try:
            await self._unregister_llm_provider()
            if owns_provider_adapter_type(self):
                await self._sweep_native_provider_instances()
        finally:
            try:
                clear_token_source(self._provider_token)
            except Exception as e:
                logger.warning(f"[mmx] 清理模块级令牌来源失败: {e}")
            try:
                if unregister_provider_adapter_type(self):
                    logger.info("[mmx] 已注销 MiniMax Code 供应商适配器")
            except Exception as e:
                logger.warning(f"[mmx] 注销 MiniMax Code 供应商适配器失败: {e}")

    @asynccontextmanager
    async def _matrix_login(self) -> AsyncIterator[bool]:
        """在一次 Matrix 业务内只使用开始时的 OAuth 登录。"""
        login = self._token_store.load()
        if login is None or not login.login_epoch:
            yield False
            return

        credentials = partial(
            self._matrix_oauth_credentials, expected_epoch=login.login_epoch
        )
        _, token = await credentials()
        refresh = partial(credentials, force_refresh=True)
        with self._matrix.use_credentials(credentials, refresh):
            yield bool(token)

    async def _matrix_credentials(self) -> tuple[str, str]:
        region, token = await self._matrix_oauth_credentials()
        if not token and self._static_keys:
            return self._region, self._static_keys[0]
        return region, token

    async def _website_credentials(self) -> tuple[str, str]:
        return await self._matrix_oauth_credentials()

    async def _refresh_matrix_token(self) -> tuple[str, str]:
        return await self._matrix_oauth_credentials(force_refresh=True)

    def _load_matrix_login(self, expected_epoch: str | None) -> OAuthToken | None:
        token = self._token_store.load()
        if expected_epoch is not None:
            if token is None:
                raise MiniMaxError(ErrorCategory.AUTH, LOGIN_HINT)
            if token.login_epoch != expected_epoch:
                raise MiniMaxError(ErrorCategory.AUTH, "MiniMax 账号已切换，请重新发起调用")
        return token

    async def _matrix_oauth_credentials(
        self, *, force_refresh: bool = False, expected_epoch: str | None = None
    ) -> tuple[str, str]:
        token = self._load_matrix_login(expected_epoch)
        if token is None:
            return self._region, ""
        if not force_refresh and not token.is_expired():
            return token.region, token.access_token

        async with self._refresh_lock:
            current = self._load_matrix_login(expected_epoch)
            if current is None or current.login_epoch != token.login_epoch:
                return self._region, ""
            if current != token and not current.is_expired():
                return current.region, current.access_token
            try:
                refreshed = await self._oauth.refresh(
                    current.refresh_token, current.region, login_epoch=current.login_epoch
                )
            except OAuthError as exc:
                same_login = self._load_matrix_login(expected_epoch) == current
                if same_login and exc.code in _REFRESH_FATAL_CODES:
                    self._token_store.clear()
                logger.warning(f"[mmx] OAuth Token 刷新失败: {exc}")
                return self._region, ""
            # 刷新期间发生登出或换账号时，旧响应不能恢复或覆盖当前登录。
            if self._load_matrix_login(expected_epoch) != current:
                return self._region, ""
            self._token_store.save(refreshed)
            return refreshed.region, refreshed.access_token

    def _ensure_token_login_epoch(self) -> None:
        """为旧登录态持久化一次登录 epoch。"""
        token = self._token_store.load()
        if token and token.ensure_login_epoch():
            self._token_store.save(token)

    def _has_open_key(self) -> bool:
        """是否有可用于开放平台的 Key（配置的 Key 池/固定 Key，或登录获取的 Key）。"""
        return self._key_pool is not None or bool(self._client.api_key)

    async def _sync_login_key(self, *, refetch: bool = False) -> bool:
        """把登录账号的开放平台 Key 与配置的 Key 合并去重，多于 1 个时进 Key 池。

        Key 按登录 epoch 持久化一次；重新登录（epoch 变化）或 refetch 时重新获取，
        区域跟随登录。返回当前是否有可用的开放平台 Key。
        """
        generation = self._login_generation
        self._ensure_token_login_epoch()
        token = self._token_store.load()
        key = ""
        if token is not None:
            key = "" if refetch else self._api_key_store.load(token.login_epoch)
            # 配置了 Key 时启动不主动请求账户接口（避免启动期依赖登录态），
            # 登录动作（refetch）仍会获取并并入池
            if not key and (refetch or not self._static_keys):
                try:
                    key = await self._account.fetch_api_key()
                except (MiniMaxError, httpx.HTTPError) as e:
                    # 网络故障同样只记录：启动期不能因账户接口不可达而中断插件初始化
                    logger.warning(f"[mmx] 获取登录账号的开放平台 API Key 失败: {e}")
                if (
                    not self._login_is_current(generation)
                    or self._load_matrix_login(token.login_epoch) is None
                ):
                    return self._has_open_key()
                if key:
                    self._api_key_store.save(token.login_epoch, key)

        keys = unique_keys([*self._static_keys, key])
        if token is None or not key:
            # 没有登录 Key：回到配置默认地址，登录 Key 已从池里移除
            base_url = self._default_base_url
        else:
            base_url = self._base_url_override or REGIONS.get(token.region, REGIONS["cn"])

        if len(keys) > 1:
            pool = self._key_pool or KeyPool(keys, self._region)
            pool.set_keys(keys)
            self._key_pool = pool
            self._client.set_key_getter(pool.get_key)
            self._client.set_credentials("", base_url)
        else:
            self._key_pool = None
            self._client.set_key_getter(None)
            self._client.set_credentials(keys[0] if keys else "", base_url)
        self._service._set_configured(bool(keys))
        self._ensure_key_quota_task()
        return bool(keys)

    def _ensure_key_quota_task(self) -> None:
        """池存在且插件已启动时，确保额度刷新循环在跑。"""
        if not self._started or self._key_pool is None:
            return
        if self._key_quota_task is not None and not self._key_quota_task.done():
            return
        self._key_quota_task = asyncio.create_task(self._key_quota_loop())

    async def _key_quota_loop(self) -> None:
        """后台按 TTL 刷新 Key 池额度，选 Key 时才能优先用剩余额度多的那个。"""
        while True:
            pool = self._key_pool
            if pool is None:
                return
            try:
                failures = await pool.refresh_if_stale(self._quota.info, force=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failures = [f"额度刷新失败: {e}"]
            for failure in failures:
                logger.debug(f"[mmx] {failure}")
            await asyncio.sleep(KeyPool.QUOTA_CACHE_TTL)

    async def _on_pool_error(
        self, key_index: int, model: str, error: MiniMaxError
    ) -> None:
        """请求遇额度或鉴权错误时更新 Key 池，避免继续选中同一个 Key。"""
        if self._key_pool is None:
            return
        if error.category is ErrorCategory.QUOTA:
            await self._key_pool.mark_model_exhausted(key_index, model)
        elif error.category is ErrorCategory.AUTH:
            await self._key_pool.mark_key_invalid(key_index)

    def _login_key_notice(self, has_key: bool) -> str:
        """登录成功回复里追加的 API Key 获取结果。"""
        if not has_key:
            return "\n未能自动获取 API Key，图片、视频、语音等功能请在插件配置中填写 api_key。"
        if self._static_keys:
            return "\n已登录账号获取的 API Key 已并入 Key 池，与配置的 Key 去重后统一按额度轮换。"
        return "\n已自动获取 API Key，图片、视频、语音等功能无需再填写 api_key。"

    def _provider_credentials(self) -> tuple[str, str]:
        """从同一份登录态读取 access token 与登录 epoch。"""
        token = self._token_store.load()
        if not token:
            return "", ""
        return token.access_token, token.login_epoch

    def _provider_token(self) -> str:
        """LLM Provider 当前访问令牌（每次请求读取，令牌轮换即时生效）。"""
        token = self._token_store.load()
        return token.access_token if token else ""

    def _provider_region(self) -> str:
        """LLM Provider 当前请求区域（跟随登录态，未登录返回空串由兜底区域接管）。"""
        token = self._token_store.load()
        return token.region if token else ""

    def _provider_effort(self) -> str:
        """LLM Provider 当前推理档位（工作台实时读取，改档下一请求生效）。"""
        return self._thinking_effort

    async def _provider_refresh(self) -> None:
        """Provider 401 时的强制刷新钩子；失败抛 MiniMaxError 由调用方中止重试。"""
        _, token = await self._refresh_matrix_token()
        if not token:
            raise MiniMaxError(ErrorCategory.AUTH, "登录凭据已失效，请重新 /mmx login")

    async def _register_llm_provider(self) -> bool:
        """按登录账号注册或切换运行时 MiniMax Code 供应商。"""
        token = self._token_store.load()
        if not token or not owns_provider_adapter_type(self):
            return False
        if token.ensure_login_epoch():
            self._token_store.save(token)
        manager = self.context.provider_manager
        if self._llm_provider is not None:
            if (
                self._llm_provider_login_epoch == token.login_epoch
                and self._llm_provider_region == token.region
                and manager.inst_map.get(PROVIDER_ID) is self._llm_provider
            ):
                return True
            await self._unregister_llm_provider()
            if not owns_provider_adapter_type(self):
                return False
        previous = manager.inst_map.get(PROVIDER_ID)
        if previous is not None:
            previous_owner = getattr(previous, "_mmx_runtime_owner", None)
            if (
                type(previous) is not MiniMaxCodeProvider
                or getattr(previous_owner, "_llm_provider", None) is not previous
            ):
                raise ValueError(f"供应商类型 {PROVIDER_TYPE} 的运行时 ID {PROVIDER_ID} 已被占用")
        provider = MiniMaxCodeProvider(
            region=token.region,
            token_getter=self._provider_token,
            auth_refresher=self._provider_refresh,
            credentials_getter=self._provider_credentials,
            catalog_credentials_getter=self._matrix_oauth_credentials,
            region_getter=self._provider_region,
            effort_getter=self._provider_effort,
        )
        provider._mmx_runtime_owner = self
        self._llm_provider = provider
        self._llm_provider_login_epoch = token.login_epoch
        self._llm_provider_region = token.region
        try:
            if previous is not None:
                self._detach_provider_instance(previous)
            manager.provider_insts.append(provider)
            manager.inst_map[PROVIDER_ID] = provider
        except Exception:
            await self._unregister_llm_provider()
            raise
        logger.info(
            f"[mmx] MiniMax Code LLM Provider 已注册（{PROVIDER_ID}），"
            "请在 WebUI 会话/Agent 设置中选择该供应商"
        )
        return True

    def _detach_provider_instance(self, provider: MiniMaxCodeProvider) -> None:
        manager = self.context.provider_manager
        pid = provider.provider_config["id"]
        if manager.inst_map.get(pid) is provider:
            del manager.inst_map[pid]
        manager.provider_insts[:] = [
            inst for inst in manager.provider_insts if inst is not provider
        ]
        if getattr(manager, "curr_provider_inst", None) is provider:
            manager.curr_provider_inst = None

    async def _unregister_llm_provider(self) -> None:
        provider = self._llm_provider
        if provider is None:
            self._llm_provider_login_epoch = ""
            self._llm_provider_region = ""
            return
        try:
            self._detach_provider_instance(provider)
        except Exception as e:
            logger.warning(f"[mmx] 注销运行时 LLM Provider 失败: {e}")

        self._llm_provider = None
        self._llm_provider_login_epoch = ""
        self._llm_provider_region = ""
        try:
            await provider.terminate()
        except Exception as e:
            logger.warning(f"[mmx] 关闭旧 LLM Provider 失败: {e}")

    async def _sync_provider_source(self) -> None:
        """按开关同步提供商源；开关只控制配置写入，不影响实例恢复。"""
        if not owns_provider_adapter_type(self):
            return
        if not self._auto_create_provider_source:
            self._provider_source_state = "disabled"
            self._provider_source_warning = ""
        else:
            await self._ensure_provider_source()
            if self._provider_source_warning:
                await self._register_llm_provider()
        await self._recover_provider_instances()

    async def _ensure_provider_source(self) -> None:
        """把 mmx_minimax_code 提供商源与默认模型条目写入 AstrBot 配置。

        同 ID 且类型为 minimax_code 的非托管源视为用户自建，不接管不告警；
        其余占用（类型不同）不改写并记录告警（工作台弹提示）；
        模型条目只补缺，用户自定义或修改过的条目保持原样。
        """
        self._provider_source_warning = ""
        self._provider_source_state = ""
        config = self.context.get_config()
        manager = self.context.provider_manager

        sources = config.setdefault("provider_sources", [])
        if manager.provider_sources_config is not sources:
            manager.provider_sources_config = sources

        existing = next(
            (
                s
                for s in sources
                if isinstance(s, dict) and s.get("id") == PROVIDER_SOURCE_ID
            ),
            None,
        )
        if existing is not None and existing.get("managed_by") != MANAGED_BY:
            if existing.get("type") == PROVIDER_TYPE:
                self._provider_source_state = "user_managed"
                logger.info(
                    f"[mmx] 检测到用户手动创建的 MiniMax Code 提供商源 {PROVIDER_SOURCE_ID}，"
                    "插件不接管"
                )
                return
            self._provider_source_state = "conflict"
            self._provider_source_warning = (
                f"提供商源 ID {PROVIDER_SOURCE_ID} 已被其他配置占用，"
                "插件未写入 MiniMax Code 源；请处理重名后重载插件。"
            )
            logger.warning(f"[mmx] {self._provider_source_warning}")
            return

        self._provider_source_state = "managed"
        dirty = False
        if existing is None:
            sources.append(
                {
                    "id": PROVIDER_SOURCE_ID,
                    "type": PROVIDER_TYPE,
                    "provider_type": "chat_completion",
                    "provider": "minimax",
                    "enable": True,
                    "key": [API_KEY_NOTICE],
                    "api_base": API_BASE_PLACEHOLDER,
                    "timeout": 120,
                    "proxy": "",
                    "custom_headers": {},
                    "managed_by": MANAGED_BY,
                }
            )
            dirty = True
        elif existing.get("api_base") == "由插件按登录区域自动注入（agent.minimax.cn / agent.minimax.io）":
            existing["api_base"] = API_BASE_PLACEHOLDER
            dirty = True

        providers = config.setdefault("provider", [])
        for model, context_tokens in MODEL_CONTEXT_TOKENS.items():
            entry_id = f"{PROVIDER_SOURCE_ID}/{model}"
            if any(isinstance(p, dict) and p.get("id") == entry_id for p in providers):
                continue
            providers.append(
                {
                    "id": entry_id,
                    "enable": True,
                    "provider_source_id": PROVIDER_SOURCE_ID,
                    "model": model,
                    "modalities": ["text", "tool_use"],
                    "custom_extra_body": {},
                    "max_context_tokens": context_tokens,
                }
            )
            dirty = True

        if dirty:
            self._provider_source_save_pending = True
        if dirty or self._provider_source_save_pending:
            saved = await config.save_config_async()
            self._provider_source_save_pending = False
            if saved and existing is None:
                logger.info("[mmx] 已保存 MiniMax Code 提供商源 %s", PROVIDER_SOURCE_ID)

    async def _retire_native_providers(self, *, stale_only: bool) -> tuple[int, int]:
        """按类的来源识别旧模块，只关闭仍占有该 ID 的原生实例。"""
        manager = self.context.provider_manager
        terminated = failed = 0
        for inst in list(manager.provider_insts):
            if not owns_provider_adapter_type(self):
                break
            cls = type(inst)
            if (
                cls.__module__ != MiniMaxCodeProvider.__module__
                or cls.__qualname__ != MiniMaxCodeProvider.__qualname__
                or (stale_only and cls is MiniMaxCodeProvider)
                or getattr(inst, "_mmx_runtime_owner", None) is not None
            ):
                continue
            pid = inst.provider_config["id"]
            if manager.inst_map.get(pid) is not inst:
                continue
            # 宿主按 ID 在 await 后删除映射；这里先摘下旧对象，再等待它关闭。
            inst = cast(MiniMaxCodeProvider, inst)
            self._detach_provider_instance(inst)
            try:
                await inst.terminate()
                terminated += 1
            except Exception as e:
                if owns_provider_adapter_type(self) and pid not in manager.inst_map:
                    manager.inst_map[pid] = inst
                    manager.provider_insts.append(inst)
                failed += 1
                logger.warning(f"[mmx] 终止旧 MiniMax Code 实例 {pid} 失败: {e}")
        return terminated, failed

    async def _sweep_native_provider_instances(self) -> None:
        terminated, failed = await self._retire_native_providers(stale_only=False)
        if terminated or failed:
            failures = f"{failed} 个终止失败，" if failed else ""
            logger.info(
                f"[mmx] 已终止 {terminated} 个旧 MiniMax Code 供应商实例，"
                f"{failures}重载后自动恢复"
            )

    async def _recover_provider_instances(self) -> None:
        """热环境（插件重载或登录同步）下恢复 MiniMax Code 原生供应商实例。

        终止旧模块残留实例，按启用的 minimax_code 来源下仍启用的模型条目补加载
        （来源禁用或配置格式异常时跳过）；健康实例跳过；冷启动交给 AstrBot 原生加载。
        """
        if not owns_provider_adapter_type(self):
            return
        manager = self.context.provider_manager
        config = self.context.get_config()
        hot = getattr(manager, _PROVIDER_HOT_FLAG, False) or bool(
            manager.provider_insts or manager.inst_map
        )
        if not hot:
            logger.debug("[mmx] 冷启动：MiniMax Code 实例交由 AstrBot 原生加载")
            return
        provider_sources = config.get("provider_sources")
        provider_entries = config.get("provider")
        if not isinstance(provider_sources, list) or not isinstance(
            provider_entries, list
        ):
            logger.warning(
                "[mmx] provider 配置格式异常（应为列表），跳过 MiniMax Code 实例恢复"
            )
            return
        source_types = {}
        disabled_sources = set()
        for source in provider_sources:
            if not isinstance(source, dict):
                continue
            source_types[source.get("id")] = source.get("type")
            if source.get("enable", True) is False:
                disabled_sources.add(source.get("id"))
        entries = [
            entry
            for entry in provider_entries
            if isinstance(entry, dict)
            and source_types.get(entry.get("provider_source_id")) == PROVIDER_TYPE
            and entry.get("provider_source_id") not in disabled_sources
        ]
        terminated, terminated_failed = await self._retire_native_providers(stale_only=True)
        loaded = load_failed = 0
        for entry in entries:
            if not owns_provider_adapter_type(self):
                return
            pid = str(entry.get("id") or "")
            if not entry.get("enable", True):
                continue
            if pid in manager.inst_map:
                continue
            try:
                await manager.load_provider(dict(entry))
            except Exception as e:
                load_failed += 1
                logger.warning(
                    f"[mmx] 恢复 MiniMax Code 模型 {pid} 失败"
                    f"（下次同步或重载插件可重试）: {e}"
                )
                continue
            if pid not in manager.inst_map:
                load_failed += 1
                logger.warning(f"[mmx] 模型 {pid} 加载后未进入实例表（可能被 AstrBot 跳过）")
                continue
            loaded += 1
        pending = terminated_failed + load_failed
        if pending:
            logger.warning(
                f"[mmx] MiniMax Code 实例恢复结果：成功终止 {terminated} 个旧实例，"
                f"成功加载 {loaded} 个模型，{pending} 项待重试失败"
            )
        elif terminated or loaded:
            logger.info(
                f"[mmx] MiniMax Code 实例恢复完成：终止 {terminated} 个旧实例，"
                f"加载 {loaded} 个模型"
            )
        else:
            logger.debug("[mmx] MiniMax Code 实例均为最新，无需恢复")
        # 有待恢复失败项时保留热标记，下次同步或显式恢复可重试
        if owns_provider_adapter_type(self):
            setattr(manager, _PROVIDER_HOT_FLAG, bool(pending))

    async def _auto_signin_loop(self) -> None:
        """自动签到：启动即巡检一次，此后每 30 分钟一次；上游按天幂等，本地仅省调用。"""
        logger.info("[mmx] 自动签到已开启（每 30 分钟巡检）")
        while True:
            try:
                await self._auto_signin_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[mmx] 自动签到任务异常: {e}")
            await asyncio.sleep(30 * 60)

    async def _auto_signin_once(self) -> None:
        today = _time.strftime("%Y-%m-%d")
        if self._signin_claimed_day == today:
            return
        if not self._token_store.load():
            return
        try:
            result = await self._account.signin_claim()
        except MiniMaxError as e:
            logger.warning(f"[mmx] 自动签到失败: {e}")
            return
        self._signin_claimed_day = today
        logger.info(
            f"[mmx] 自动签到完成：第 {result.get('day_no')} 天，积分 {result.get('points')}"
        )

    @staticmethod
    def _matrix_error_text(exc: MiniMaxError) -> str:
        """AUTH 错误保留 /mmx login 指引，其余走友好文案。"""
        if exc.category is ErrorCategory.AUTH:
            return str(exc)
        return friendly_message(exc)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mmx_group.command("login")
    async def mmx_login(self, event: AstrMessageEvent):
        """登录 MiniMax 账号（OAuth 设备授权），解锁搜图/以图搜图/音乐音效。"""
        session_key = getattr(event, "unified_msg_origin", "") or event.message_str
        if session_key in self._login_sessions:
            yield event.plain_result(
                "当前会话已有进行中的登录流程，请先完成或等待超时。"
            )
            return
        self._login_sessions.add(session_key)
        try:
            async for result in self._run_login_flow(event):
                yield result
        finally:
            self._login_sessions.discard(session_key)

    async def _run_login_flow(self, event: AstrMessageEvent):
        """两阶段登录：1) 会话内选择区域；2) 设备授权 + 自动轮询绑定。"""
        generation = self._login_generation
        yield event.plain_result(
            "请选择 MiniMax 账号服务区域：\n"
            "1. 国内站 (cn) - https://account.minimax.cn\n"
            "2. 国际站 (global) - https://account.minimax.io\n"
            "输入 1 或 2 继续，输入 c 取消。（60 秒内有效）"
        )
        choice: dict[str, str] = {}
        initiator_id = event.get_sender_id()

        @session_waiter(timeout=60)
        async def region_waiter(controller: SessionController, ev: AstrMessageEvent):
            if ev.get_sender_id() != initiator_id:
                controller.keep(60, reset_timeout=False)  # 群聊中忽略非发起人的回复
                return
            text = ev.message_str.strip().lower()
            if text in {"1", "cn", "国内", "国内站"}:
                choice["region"] = "cn"
            elif text in {"2", "global", "en", "国际", "国际站", "海外"}:
                choice["region"] = "global"
            elif text in {"c", "cancel", "取消"}:
                choice["region"] = ""
            else:
                await ev.send(ev.plain_result("输入无效，请输入 1、2 或 c。"))
                controller.keep(60, reset_timeout=True)
                return
            controller.stop()

        try:
            await region_waiter(event)
        except TimeoutError:
            yield event.plain_result("登录已超时取消。")
            return
        region = choice.get("region")
        if region is None:
            yield event.plain_result("登录流程已结束。")
            return
        if not region:
            yield event.plain_result("已取消登录。")
            return

        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        try:
            auth_info = await self._oauth.start_device_authorization(region)
        except OAuthError as e:
            yield event.plain_result(f"发起设备授权失败: {e}")
            return
        yield event.plain_result(
            "🔗 请打开链接完成 MiniMax 账号授权：\n"
            f"{auth_info.verification_uri_complete}\n"
            f"🔑 验证码：{auth_info.user_code}\n"
            f"⏳ 有效期：{max(1, auth_info.expires_in // 60)} 分钟\n"
            "授权完成后，Bot 将自动完成登录绑定。"
        )
        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        try:
            token = await self._oauth.poll_device_token(auth_info, region, max_wait=600)
        except OAuthError as e:
            if e.code == "access_denied":
                yield event.plain_result("❌ 授权已被拒绝。")
            elif e.code == "expired_token":
                yield event.plain_result("⏰ 授权已超时，请重新发起 /mmx login。")
            else:
                yield event.plain_result(f"登录失败: {e}")
            return
        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        self._token_store.save(token)
        has_key = await self._sync_login_key(refetch=True)
        from .mmx.llm_provider import DEFAULT_MODELS

        if self._login_is_current(generation):
            await self._sync_provider_source()
        if not self._login_is_current(generation):
            yield event.plain_result("本次登录已取消。")
            return
        state = self._provider_source_state
        if state == "user_managed":
            extra = (
                "\n检测到已手动创建的 MiniMax Code 提供商源 mmx_minimax_code，"
                "插件不会接管，请在会话或 Agent 设置中选择它。"
            )
        elif state == "conflict":
            extra = (
                "\n提供商源 ID mmx_minimax_code 已被其他配置占用，已回退为运行时注册，"
                "会话/Agent 设置中仍可直接选择 mmx_minimax_code。"
            )
        elif state == "disabled":
            extra = (
                "\n已关闭自动创建提供商源：请管理员前往 WebUI「模型供应商 → 新增供应商」，"
                "选择 minimax_code 并添加提供商源与模型；请求区域会自动跟随本次登录。"
            )
        elif state == "managed":
            extra = (
                "\n已在「模型供应商」页注册提供商源 mmx_minimax_code"
                f"（默认模型 {' / '.join(DEFAULT_MODELS)}，可继续添加自定义模型），"
                "会话或 Agent 设置选择后对话走 MiniMax Code 官方通道（可用签到积分）。"
            )
        else:
            extra = "\n提供商源同步未完成，详见日志。"
        yield event.plain_result(
            f"✅ MiniMax 账号登录成功（{'国内站' if region == 'cn' else '国际站'}）！\n"
            "已解锁搜图、以图搜图、AI 音乐与音效生成能力。"
            + extra
            + self._login_key_notice(has_key)
        )

    def _login_is_current(self, generation: int) -> bool:
        return self._terminate_task is None and generation == self._login_generation

    async def _logout(self) -> bool:
        self._login_generation += 1
        token = self._token_store.load()
        self._token_store.clear()
        self._api_key_store.clear()
        await self._sync_login_key()
        if self._web_api is not None:
            await self._web_api.cancel_login_sessions()
        if token is None:
            return False
        await self._oauth.revoke(token.refresh_token, token.region)
        return True

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mmx_group.command("logout")
    async def mmx_logout(self, event: AstrMessageEvent):
        """退出 MiniMax 账号登录并清除本地 Token。"""
        if not await self._logout():
            yield event.plain_result("当前未登录 MiniMax 账号。")
            return
        await self._unregister_llm_provider()
        yield event.plain_result(
            "已退出 MiniMax 账号登录。\n"
            "若默认聊天模型为 mmx_minimax_code，请在 WebUI 切换其他供应商，"
            "否则对话会因未登录而失败。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mmx_group.command("signin")
    async def mmx_signin(self, event: AstrMessageEvent):
        """领取今日 MiniMax Code 签到积分（按天幂等，重复领取不叠加）。"""
        if not self._token_store.load():
            yield event.plain_result(
                "签到需要已登录的 MiniMax 账号，请管理员先发送 /mmx login 完成绑定。"
            )
            return
        try:
            result = await self._account.signin_claim()
        except MiniMaxError as e:
            yield event.plain_result(f"签到失败：{self._matrix_error_text(e)}")
            return
        lines = [
            f"✅ 签到成功（第 {result.get('day_no')} 天），积分 +{result.get('points')}。"
        ]
        try:
            status = await self._account.signin_status()
            days = status.get("days")
            if isinstance(days, list) and days:
                lines.append(
                    f"签到周期共 {len(days)} 天，可用 /mmx usage 查看积分详情。"
                )
        except MiniMaxError:
            pass
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mmx_group.command("usage")
    async def mmx_usage(self, event: AstrMessageEvent):
        """查询 MiniMax Code 账号积分与套餐余量（需已登录）。"""
        if not self._token_store.load():
            yield event.plain_result(
                "用量查询需要已登录的 MiniMax 账号，请管理员先发送 /mmx login 完成绑定。"
            )
            return
        lines: list[str] = []
        identity = None
        try:
            identity = await self._account.identity()
            lines.append(
                f"账号：{identity.user_name or identity.real_user_id}"
                f"（{identity.email or '邮箱未公开'}）"
            )
        except MiniMaxError as e:
            lines.append(f"账号信息获取失败：{self._matrix_error_text(e)}")

        fallback_text = "未知"
        try:
            pool = await self._account.credit_pool()
            fallback = pool.get("token_plan_credit_fallback_enabled")
            if fallback is not None:
                fallback_text = "已开启" if fallback else "未开启"
        except MiniMaxError as e:
            fallback_text = f"查询失败（{self._matrix_error_text(e)}）"
        balance = identity.credit_balance if identity else ""
        lines.append(f"积分余额：{balance or '未知'}（积分兜底：{fallback_text}）")

        try:
            details = await self._account.credit_details()
            items = details.get("details")
            if isinstance(items, list) and items:
                remain_total = 0.0
                for item in items[:3]:
                    if not isinstance(item, dict):
                        continue
                    expire = item.get("expire_at_ms")
                    expire_text = (
                        _time.strftime("%Y-%m-%d", _time.localtime(expire / 1000))
                        if isinstance(expire, (int, float))
                        else "未标注"
                    )
                    lines.append(
                        f"- 积分条目：剩余 {item.get('remaining_amount', '?')}"
                        f" / {item.get('granted_amount', '?')}，到期 {expire_text}"
                    )
                for item in items:
                    if isinstance(item, dict):
                        try:
                            remain_total += float(item.get("remaining_amount") or 0)
                        except (TypeError, ValueError):
                            pass
                lines.append(f"积分明细：共 {len(items)} 条，剩余合计 {remain_total:g}")
            else:
                lines.append("积分明细：暂无条目")
        except MiniMaxError as e:
            lines.append(f"积分明细查询失败：{self._matrix_error_text(e)}")

        try:
            group_id = identity.group_id if identity else ""
            remains = await self._account.remains(group_id)
            models = remains.get("model_remains")
            if isinstance(models, list) and models:
                for model in models[:5]:
                    if not isinstance(model, dict):
                        continue
                    normalized = normalize_model_quota(model)
                    windows = (normalized["current"], normalized["weekly"])
                    if any(
                        window["unavailable"] or window["remaining_percent"] is not None
                        for window in windows
                    ):
                        usage = "；".join(_format_model_quota_windows(normalized))
                    else:
                        usage = f"剩余 {model.get('usage_count', '?')} 次"
                    lines.append(f"- 套餐 {model.get('model_name', '?')}：{usage}")
            else:
                lines.append("套餐余量：暂无数据")
        except MiniMaxError as e:
            lines.append(f"套餐余量查询失败：{self._matrix_error_text(e)}")

        try:
            status = await self._account.signin_status()
            days = status.get("days")
            if isinstance(days, list):
                today = next(
                    (d for d in days if isinstance(d, dict) and d.get("is_today")), None
                )
                tip = (
                    f"今日第 {today.get('day_no')} 天（{today.get('points')} 积分）"
                    if today
                    else "今日暂无记录"
                )
                lines.append(f"签到：周期 {len(days)} 天，{tip}")
        except MiniMaxError:
            pass
        yield event.plain_result("\n".join(lines))

    @mmx_group.command("search-image")
    async def mmx_search_image(self, event: AstrMessageEvent, *, query: str = ""):
        """搜图并下载。用法: /mmx search-image <关键词> [--n 数量]"""
        raw_args = _command_tail(event, query)
        if not raw_args:
            yield event.plain_result("用法: /mmx search-image <关键词> [--n 数量]")
            return
        try:
            args = parse_image_search_command(raw_args)
        except DirectCommandError as e:
            yield event.plain_result(str(e))
            return
        try:
            resp = await search_and_download(
                self._matrix,
                self._matrix_media,
                str(self._cache_dir),
                args.query,
                args.n,
            )
        except MiniMaxError as e:
            yield event.plain_result(self._matrix_error_text(e))
            return
        except Exception as e:
            logger.error(f"[mmx] 搜图失败: {e}")
            yield event.plain_result(f"搜图失败: {e}")
            return
        if not resp.get("ok"):
            yield event.plain_result(resp.get("error") or "未找到相关图片。")
            return
        if resp.get("file_paths"):
            for path in resp["file_paths"]:
                yield event.image_result(path)
            return
        yield event.plain_result(
            "图片下载失败，可直接访问：\n" + "\n".join(resp.get("image_urls", []))
        )

    @mmx_group.command("reverse-image")
    async def mmx_reverse_image(self, event: AstrMessageEvent, *, image: str = ""):
        """以图搜图。用法: /mmx reverse-image [图片URL]（可附带或引用图片）"""
        image_input = _command_tail(event, image)
        trusted_local = False
        if not image_input:
            extracted, saw_image = await extract_image_input(
                event.get_messages(),
                image_type=Comp.Image,
                reply_type=Comp.Reply,
                event=event,
            )
            if not extracted:
                if saw_image:
                    yield event.plain_result(
                        "检测到了图片，但当前无法在本地解析。请直接发送图片或提供图片 URL 后重试。"
                    )
                else:
                    yield event.plain_result(
                        "请附带/引用一张图片，或提供图片 URL：/mmx reverse-image <图片URL>"
                    )
                return
            image_input = extracted
            trusted_local = True  # 聊天图片已落盘 AstrBot 临时目录，属可信来源
        try:
            image_url = await self._reverse_image_tool.resolve_image_url(
                image_input, trusted_local=trusted_local
            )
            items = await self._matrix.image_reverse_search(image_url)
        except MediaTransferError as e:
            yield event.plain_result(str(e))
            return
        except MiniMaxError as e:
            yield event.plain_result(self._matrix_error_text(e))
            return
        except Exception as e:
            logger.error(f"[mmx] 以图搜图失败: {e}")
            yield event.plain_result(f"以图搜图失败: {e}")
            return
        if not items:
            yield event.plain_result("未找到相似图片或出处。")
            return
        yield event.plain_result(format_reverse_results(items))

    def _start_media_command(
        self, event: AstrMessageEvent, results: AsyncGenerator[MessageChain, None],
    ) -> bool:
        """登记直接指令的后台任务，向发起会话回送结果。"""
        stop = active_event_registry.get_background_stop_signal(event)
        if stop.is_set():
            return False
        umo = event.unified_msg_origin

        async def deliver() -> None:
            try:
                with self._service._media_operation():
                    if stop.is_set():
                        return
                    async with aclosing(results):
                        message = await anext(results)
                    self._service._check_closed()
                    if not stop.is_set():
                        await self._send_media_result(event, umo, message)
            except Exception:
                logger.exception("[mmx] 无法向 %s 回送媒体指令结果", umo)

        with self._service._media_operation():
            task = asyncio.create_task(deliver())
            active_event_registry.register_background_task(event, task)
        return True

    async def _send_media_result(
        self, event: AstrMessageEvent, umo: str, message: MessageChain,
    ) -> None:
        if event.platform_meta.support_proactive_message:
            try:
                if await self.context.send_message(umo, message):
                    return
            except NotImplementedError:
                pass
        await event.send(message)

    @mmx_group.command("music")
    async def mmx_music(self, event: AstrMessageEvent, *, prompt: str = ""):
        """AI 音乐生成。用法: /mmx music <提示词> [--lyrics 歌词] [--format mp3]"""
        raw_args = _command_tail(event, prompt)
        if not raw_args:
            yield event.plain_result(
                "用法: /mmx music <提示词> [--lyrics 歌词] [--format mp3]"
            )
            return
        try:
            args = parse_music_command(raw_args)
        except DirectCommandError as e:
            yield event.plain_result(str(e))
            return
        if self._start_media_command(event, self._music_results(event, args)):
            yield event.plain_result("音乐已转入后台生成，完成后会发到本会话。")

    async def _music_results(self, event: AstrMessageEvent, args: MusicCommandArgs):
        try:
            item = await self._matrix.batch_text_to_music(
                args.prompt, args.lyrics, args.audio_format
            )
        except MiniMaxError as e:
            yield event.plain_result(self._matrix_error_text(e))
            return
        except Exception as e:
            logger.error(f"[mmx] 音乐生成失败: {e}")
            yield event.plain_result(f"音乐生成失败: {e}")
            return
        async for result in self._deliver_audio(
            event, item, f"mmx_music_{uuid.uuid4().hex}.{args.audio_format}",
            record_type=_WebChatMusicRecord if event.get_platform_name() == "webchat" else Record,
        ):
            yield result

    @mmx_group.command("sfx")
    async def mmx_sfx(self, event: AstrMessageEvent, *, prompt: str = ""):
        """AI 音效生成。用法: /mmx sfx <音效描述>"""
        text = _command_tail(event, prompt)
        if not text.strip():
            yield event.plain_result("用法: /mmx sfx <音效描述>")
            return
        yield event.plain_result("🔊 音效生成中（可能需要几分钟）...")
        try:
            item = await self._matrix.batch_text_to_audio(text.strip())
        except MiniMaxError as e:
            yield event.plain_result(self._matrix_error_text(e))
            return
        except Exception as e:
            logger.error(f"[mmx] 音效生成失败: {e}")
            yield event.plain_result(f"音效生成失败: {e}")
            return
        async for result in self._deliver_audio(
            event, item, f"mmx_sfx_{uuid.uuid4().hex}.mp3"
        ):
            yield result

    async def _deliver_audio(
        self, event: AstrMessageEvent, item: dict, filename: str, *, record_type: type[Record] = Record,
    ):
        """下载生成音频到临时目录并以语音组件发送，失败回退链接。"""
        output_url = str(item.get("output_url") or "")
        if not output_url:
            yield event.plain_result("生成完成，但服务端未返回音频地址。")
            return
        dest = self._cache_dir / filename
        try:
            path = await self._matrix_media.download_to_file(
                output_url, dest, allowed_dir=str(self._cache_dir)
            )
        except Exception as e:
            logger.warning(f"[mmx] 音频下载失败: {e}")
            yield event.plain_result(f"音频下载失败，可直接访问：\n{output_url}")
            return
        yield event.chain_result([record_type(file=str(path))])

    async def _handle_speech_transcribe(self, event: AstrMessageEvent, raw_args: str):
        try:
            args = parse_transcription_command(raw_args)
            options = TranscriptionOptions(
                model=args.model or self._transcription.default_model,
                response_format=args.response_format,
                language=args.language,
                timestamp_level=args.timestamp_level,
                stream=args.stream,
            )
            result = await transcribe_event(
                self._transcription, event, options, file=args.file, out=args.out
            )
        except MiniMaxError as exc:
            yield event.plain_result(friendly_message(exc))
            return
        except (ValueError, OSError) as exc:
            yield event.plain_result(str(exc))
            return
        except Exception as exc:
            logger.warning(f"[mmx] 转写失败: {exc}")
            yield event.plain_result(
                "转写未完成或状态未确认，请勿自动重复提交计费请求。"
            )
            return
        if result.get("warning"):
            yield event.plain_result(result["warning"])
        if result.get("file_path"):
            path = result["file_path"]
            yield event.chain_result([Comp.File(name=Path(path).name, file=path)])
            return
        data = result["data"]
        if isinstance(data, dict):
            content = (
                json.dumps(data, ensure_ascii=False)
                if args.response_format == "verbose_json"
                else data["text"]
            )
        else:
            content = data
        content = content or "未识别到语音。"
        for offset in range(0, len(content), 3500):
            yield event.plain_result(content[offset : offset + 3500])

    @mmx_group.command("speech")
    async def mmx_speech(self, event: AstrMessageEvent, *, text: str = ""):
        """语音合成，或用 transcribe/recognize 子命令转写音频。"""
        raw_args = _command_tail(event, text)
        parts = raw_args.strip().split(maxsplit=1)
        action = parts[0] if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        if action in {"transcribe", "recognize"}:
            async for result in self._handle_speech_transcribe(event, rest):
                yield result
            return
        try:
            args = parse_speech_command(raw_args)
        except DirectCommandError as e:
            yield event.plain_result(str(e))
            return
        if not raw_args:
            yield event.plain_result(
                "用法: /mmx speech <文本> [--voice <音色>] [--format mp3]\n"
                "例如: /mmx speech 你好世界 --speed 1.1 --subtitles"
            )
            return
        try:
            result = await self._speech.synthesize(
                text=args.text,
                model=args.model or self._default_speech_model,
                voice=(
                    args.voice
                    or self._default_speech_voice
                    or "English_expressive_narrator"
                ),
                speed=args.speed,
                volume=args.volume,
                pitch=args.pitch,
                emotion=args.emotion,
                text_normalization=args.text_normalization,
                latex_read=args.latex_read,
                audio_format=args.audio_format,
                sample_rate=args.sample_rate,
                bitrate=args.bitrate,
                channels=args.channels,
                language=args.language,
                subtitles=args.subtitles,
                pronunciation=args.pronunciation,
            )
        except MiniMaxError as e:
            yield event.plain_result(friendly_message(e))
            return
        except Exception as e:
            logger.error(f"[mmx] Speech error: {e}")
            yield event.plain_result(f"语音合成失败: {e}")
            return

        out_path = (
            self._cache_dir
            / f"mmx_speech_{uuid.uuid4().hex}.{args.audio_format}"
        )
        try:
            saved_path = await self._speech.save(result, str(out_path))
        except Exception as e:
            logger.warning(f"[mmx] 语音保存失败: {e}")
            yield event.plain_result("语音合成完成，但保存音频失败。")
            return

        if saved_path:
            yield event.chain_result([Record(file=saved_path)])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mmx_group.command("file")
    async def mmx_file(self, event: AstrMessageEvent, *, args: str = ""):
        """文件管理。用法: /mmx file upload|list|delete"""
        raw_args = _command_tail(event, args)
        try:
            parsed = parse_file_command(raw_args)
        except DirectCommandError as e:
            yield event.plain_result(str(e))
            return

        try:
            if parsed.action == "upload":
                safe_file = resolve_existing_data_path(
                    str(self._plugin_data_dir),
                    parsed.file or "",
                    self._extra_dirs,
                )
                if safe_file is None:
                    allowed = [f"- {self._plugin_data_dir}"]
                    allowed.extend(f"- {d}" for d in self._extra_dirs)
                    yield event.plain_result(
                        "file 必须位于以下目录内：\n" + "\n".join(allowed)
                    )
                    return
                if not safe_file.is_file():
                    yield event.plain_result(f"文件不存在: {parsed.file}")
                    return
                result = await self._files.upload(
                    str(safe_file),
                    purpose=parsed.purpose,
                )
                item = _file_payload(result)
                file_id = item.get("file_id") or item.get("id") or "未知"
                filename = item.get("filename") or item.get("name") or parsed.file
                lines = [
                    "文件上传完成。",
                    f"file_id: {file_id}",
                    f"filename: {filename}",
                    f"purpose: {item.get('purpose') or parsed.purpose}",
                ]
                if "bytes" in item:
                    lines.append(f"size: {_file_size_text(item.get('bytes'))}")
                yield event.plain_result("\n".join(lines))
                return

            if parsed.action == "list":
                result = await self._files.list()
                files = result.get("files", [])
                if not files:
                    yield event.plain_result("暂无已上传文件。")
                    return
                lines = ["MiniMax 文件列表:"]
                for item in files[:20]:
                    file_id = item.get("file_id") or item.get("id") or "未知"
                    filename = item.get("filename") or item.get("name") or "未知文件"
                    purpose = item.get("purpose") or "-"
                    size = _file_size_text(item.get("bytes"))
                    lines.append(f"- {file_id} | {filename} | {purpose} | {size}")
                if len(files) > 20:
                    lines.append(f"... 还有 {len(files) - 20} 个文件未显示")
                yield event.plain_result("\n".join(lines))
                return

            result = await self._files.delete(parsed.file_id or "")
            file_id = result.get("file_id") or parsed.file_id
            yield event.plain_result(f"文件已删除: {file_id}")
        except MiniMaxError as e:
            yield event.plain_result(friendly_message(e))
        except Exception as e:
            logger.error(f"[mmx] File command error: {e}")
            yield event.plain_result(f"文件操作失败: {e}")

    @mmx_group.command("image")
    async def mmx_image(self, event: AstrMessageEvent, *, prompt: str = ""):
        """生成图片；H3 编辑可重复传 --reference-image <图片>。"""
        raw_args = _command_tail(event, prompt)
        try:
            args = parse_image_command(raw_args)
        except DirectCommandError as e:
            yield event.plain_result(str(e))
            return
        try:
            subject_ref_value = args.subject_ref
            if subject_ref_value == "":
                subject_refs, _ = await extract_image_inputs(
                    event.get_messages(),
                    image_type=Comp.Image,
                    reply_type=Comp.Reply,
                    event=event,
                    limit=1,
                )
                subject_ref_value = subject_refs[0] if subject_refs else None
                if not subject_ref_value:
                    yield event.plain_result(
                        "请为 --subject-ref 提供图片 URL 或插件数据目录内路径，或附带/引用一张图片后重试。"
                    )
                    return
            result = await self._image.generate(
                prompt=args.prompt,
                model=args.model or None,
                n=args.n,
                aspect_ratio=args.aspect_ratio,
                resolution=args.resolution,
                width=args.width,
                height=args.height,
                response_format=args.response_format,
                prompt_optimizer=args.prompt_optimizer,
                aigc_watermark=args.aigc_watermark,
                size=args.size,
                area=args.area,
                subject_ref=subject_ref_value,
                reference_images=args.reference_images,
                seed=args.seed,
            )
        except MiniMaxError as e:
            yield event.plain_result(friendly_message(e))
            return
        except Exception as e:
            logger.error(f"[mmx] Image error: {e}")
            yield event.plain_result(f"图片生成失败: {e}")
            return

        failed_items = (result.get("meta") or {}).get("failed_items") or []
        if failed_items:
            logger.warning(f"[mmx] 生图部分失败: {failed_items}")
        data = result.get("data", {})
        urls = data.get("image_urls", [])
        base64_images = data.get("image_base64", [])
        if not urls and not base64_images:
            yield event.plain_result("图片生成失败：未返回链接。")
            return

        saved = []
        try:
            saved = await self._image.save(result, out_dir=str(self._cache_dir))
        except Exception as e:
            logger.warning(f"[mmx] 图片下载失败，将尝试直接发送远程图片: {e}")

        if saved:
            yield event.image_result(saved[0])
            return

        if urls:
            yield event.image_result(urls[0])

    @mmx_group.command("video")
    async def mmx_video(self, event: AstrMessageEvent, *, prompt: str = ""):
        """生成视频。用法: /mmx video <描述> [--first-frame <图片>] [--no-wait]"""
        raw_args = _command_tail(event, prompt)
        try:
            args = parse_video_command(raw_args)
        except DirectCommandError as e:
            yield event.plain_result(str(e))
            return
        try:
            first_frame_ref = args.first_frame
            last_frame_ref = args.last_frame
            subject_image_ref = args.subject_image
            first_frame_trusted = False
            last_frame_trusted = False
            subject_image_trusted = False
            frame_flags_present = (
                args.first_frame is not None or args.last_frame is not None
            )
            image_refs: list[str] = []
            if any(
                value == ""
                for value in (args.first_frame, args.last_frame, args.subject_image)
            ):
                image_refs, _ = await extract_image_inputs(
                    event.get_messages(),
                    image_type=Comp.Image,
                    reply_type=Comp.Reply,
                    event=event,
                    limit=2,
                )
            if args.subject_image == "":
                if frame_flags_present:
                    yield event.plain_result(
                        "--subject-image 不能与 --first-frame/--last-frame 同时使用"
                    )
                    return
                if image_refs:
                    subject_image_ref = image_refs.pop(0)
                    subject_image_trusted = True
                else:
                    yield event.plain_result(
                        "请为 --subject-image 提供图片 URL 或插件数据目录内路径，或附带/引用图片后重试。"
                    )
                    return
            if args.first_frame == "":
                if image_refs:
                    first_frame_ref = image_refs.pop(0)
                    first_frame_trusted = True
                if not first_frame_ref:
                    yield event.plain_result(
                        "请为 --first-frame 提供图片 URL 或插件数据目录内路径，或附带/引用图片后重试。"
                    )
                    return
            if args.last_frame == "":
                if image_refs:
                    last_frame_ref = image_refs.pop(0)
                    last_frame_trusted = True
                if not last_frame_ref:
                    yield event.plain_result(
                        "请为 --last-frame 提供图片 URL 或插件数据目录内路径，或附带/引用图片后重试。"
                    )
                    return
            if args.subject_image is not None and frame_flags_present:
                yield event.plain_result(
                    "--subject-image 不能与 --first-frame/--last-frame 同时使用"
                )
                return
            selected_model, h3 = self._video.resolve_generation_model(
                args.model, first_frame_ref, last_frame_ref, subject_image_ref
            )
            if not args.no_wait and args.poll_interval is not None and args.poll_interval <= 0:
                raise DirectCommandError("--poll-interval 必须为正整数秒")
            if h3:
                h3.parameters(
                    selected_model, duration=args.duration, resolution=args.resolution, ratio=args.ratio,
                    has_frame=bool(first_frame_ref or last_frame_ref), has_reference=False,
                )
            elif any(value is not None for value in (args.duration, args.resolution, args.ratio)):
                raise DirectCommandError("duration、resolution 和 ratio 仅支持 H3 视频模型")
            first_frame = (
                await resolve_image(
                    first_frame_ref,
                    data_dir=None
                    if first_frame_trusted
                    else str(self._plugin_data_dir),
                    allow_trusted_local_path=first_frame_trusted,
                    extra_allowed_dirs=self._extra_dirs,
                )
                if first_frame_ref
                else None
            )
            last_frame = (
                await resolve_image(
                    last_frame_ref,
                    data_dir=None if last_frame_trusted else str(self._plugin_data_dir),
                    allow_trusted_local_path=last_frame_trusted,
                    extra_allowed_dirs=self._extra_dirs,
                )
                if last_frame_ref
                else None
            )
            subject_reference = (
                [
                    {
                        "type": "character",
                        "image": [
                            await resolve_image(
                                subject_image_ref,
                                data_dir=None
                                if subject_image_trusted
                                else str(self._plugin_data_dir),
                                allow_trusted_local_path=subject_image_trusted,
                                extra_allowed_dirs=self._extra_dirs,
                            )
                        ],
                    }
                ]
                if subject_image_ref
                else None
            )
        except Exception as e:
            yield event.plain_result(f"视频生成失败: {e}")
            return

        results = self._video_results(event, args, selected_model, first_frame, last_frame, subject_reference)
        if args.no_wait:
            with self._service._media_operation():
                async with aclosing(results):
                    reply = await anext(results)
            yield reply
        elif self._start_media_command(event, results):
            yield event.plain_result("视频已转入后台生成，完成后会发到本会话。")

    async def _video_results(
        self, event: AstrMessageEvent, args: VideoCommandArgs, selected_model: str,
        first_frame: str | None, last_frame: str | None, subject_reference: list[dict] | None,
    ):
        try:
            result = await self._video.generate(
                prompt=args.prompt,
                model=selected_model,
                first_frame_image=first_frame,
                last_frame_image=last_frame,
                subject_reference=subject_reference,
                duration=args.duration,
                ratio=args.ratio,
                resolution=args.resolution,
                callback_url=args.callback_url,
            )
            task_id = result.get("task_id", "")
            if not task_id:
                yield event.plain_result("视频任务提交失败：未返回任务 ID。")
                return
            model_label = selected_model or '""'
            task_info = f"task_id={task_id}，model={model_label}"
            if args.no_wait:
                yield event.plain_result(
                    f"视频任务已提交。{task_info}，可稍后查询生成结果。"
                )
                return

            try:
                final, saved = await wait_and_download_video(
                    self._video, task_id, model=selected_model,
                    poll_interval=args.poll_interval or self._video_poll_interval,
                    timeout=self._video_timeout, cache_dir=str(self._cache_dir),
                )
            except TimeoutError:
                yield event.plain_result(
                    f"⏰ 视频生成超时。{task_info}，请前往 MiniMax 控制台查看。"
                )
                return
            if saved:
                if event.get_platform_name() == "webchat":
                    yield event.chain_result([Comp.File(name=Path(saved).name, file=saved)])
                else:
                    yield event.chain_result([Video(file=saved)])
            elif url := final.get("video_url"):
                if event.get_platform_name() == "webchat":
                    yield event.plain_result(f"视频下载失败，可直接访问：\n{url}")
                else:
                    yield event.chain_result([Video(file=url)])
            elif final.get("file_id"):
                yield event.plain_result("视频生成完成，但下载失败，无法直接发送视频。")
            else:
                yield event.plain_result("视频生成完成，但未返回可下载文件。")
        except MiniMaxError as e:
            yield event.plain_result(friendly_message(e))
        except Exception as e:
            logger.error(f"[mmx] Video error: {e}")
            yield event.plain_result(f"视频生成失败: {e}")

    @mmx_group.command("search")
    async def mmx_search(self, event: AstrMessageEvent, *, query: str = ""):
        """联网搜索。用法: /mmx search <查询>"""
        query = _command_tail(event, query)
        if not query:
            yield event.plain_result(
                "用法: /mmx search <查询>。例如: /mmx search 今天天气"
            )
            return
        try:
            result = await self._search.query(query)
        except MiniMaxError as e:
            yield event.plain_result(friendly_message(e))
            return
        except Exception as e:
            logger.error(f"[mmx] Search error: {e}")
            yield event.plain_result(f"搜索失败: {e}")
            return

        items = result.get("organic", result.get("data", result.get("results", [])))
        if not items:
            yield event.plain_result("🔍 未找到相关结果。")
            return

        lines = ["🔍 搜索结果:"]
        for i, item in enumerate(items[:5], 1):
            if isinstance(item, dict):
                title = _clean_display_text(item.get("title"), limit=80) or f"结果 {i}"
                url = _clean_display_text(item.get("url") or item.get("link"))
                snippet = _clean_display_text(
                    item.get("snippet")
                    or item.get("summary")
                    or item.get("content")
                    or item.get("description"),
                    limit=180,
                )
                lines.append(f"\n{i}. **{title}**")
                if url:
                    lines.append(f"   {url}")
                if snippet:
                    lines.append(f"   {snippet[:200]}")
        yield event.plain_result("\n".join(lines))

    @mmx_group.command("vision")
    async def mmx_vision(self, event: AstrMessageEvent, *, prompt: str = ""):
        """图片理解。用法: /mmx vision（支持当前消息带图或引用图片）"""
        prompt = _command_tail(event, prompt) or "Describe the image."

        image_input, saw_image = await extract_image_input(
            event.get_messages(),
            image_type=Comp.Image,
            reply_type=Comp.Reply,
            event=event,
        )
        if not image_input:
            if saw_image:
                yield event.plain_result(
                    "检测到了图片，但当前无法在本地解析该图片。请改为直接发送图片，或引用一张仍可访问的图片后重试。"
                )
                return
            yield event.plain_result(
                "请附带一张图片，或引用一张图片后再发送 /mmx vision 指令。"
            )
            return

        try:
            result = await self._vision.describe(
                image=image_input,
                prompt=prompt,
                allow_trusted_local_path=True,
            )
        except MiniMaxError as e:
            yield event.plain_result(friendly_message(e))
            return
        except Exception as e:
            logger.error(f"[mmx] Vision error: {e}")
            yield event.plain_result(f"图片理解失败: {e}")
            return

        desc = _extract_vision_text(result)
        yield event.plain_result(f"🖼️ 图片分析:\n\n{desc}")

    @mmx_group.command("quota")
    async def mmx_quota(self, event: AstrMessageEvent, *, index: str = ""):
        """查询 MiniMax API 额度。用法: /mmx quota [序号] 或 /mmx quota page <页码>
        不带参数分页显示 Key 详情。带序号（如 /mmx quota 1）显示指定 Key 详情。
        """
        # 收集所有 Key
        all_keys: list[tuple[int, str]] = []  # (index, key)
        if self._key_pool is not None:
            for s in self._key_pool._states:
                all_keys.append((s.index, s.key))
        else:
            all_keys.append((0, self._client.api_key or ""))

        page_size = 3
        raw_args = _command_tail(event, index)
        page = 1
        selected_index: int | None = None

        if raw_args:
            parts = raw_args.split()
            command = parts[0].lower()
            if command in {"page", "p"}:
                if len(parts) > 2:
                    yield event.plain_result("用法: /mmx quota page <页码>")
                    return
                if len(parts) == 2:
                    try:
                        page = int(parts[1])
                    except ValueError:
                        yield event.plain_result(
                            "页码无效，请输入数字。如 /mmx quota page 2"
                        )
                        return
                if page < 1:
                    yield event.plain_result("页码必须大于 0。")
                    return
            else:
                try:
                    selected_index = int(raw_args) - 1
                except ValueError:
                    yield event.plain_result(
                        "序号无效，请输入数字。如 /mmx quota 1；翻页用 /mmx quota page 2"
                    )
                    return

        # 指定序号则只查该 Key
        if selected_index is not None:
            filtered = [(i, k) for i, k in all_keys if i == selected_index]
            if not filtered:
                yield event.plain_result(
                    f"Key 序号 {selected_index + 1} 不存在，共 {len(all_keys)} 个 Key。"
                )
                return
            keys_to_check = filtered
        else:
            total_pages = max(1, (len(all_keys) + page_size - 1) // page_size)
            if page > total_pages:
                yield event.plain_result(
                    f"页码 {page} 不存在，共 {total_pages} 页，{len(all_keys)} 个 Key。"
                )
                return
            start = (page - 1) * page_size
            keys_to_check = all_keys[start : start + page_size]

        import asyncio

        async def _fetch(api_key: str):
            try:
                result = await self._quota.info(api_key)
                return result, normalize_quota_models(result.get("model_remains", []))
            except Exception as e:
                logger.warning(f"[mmx] 额度查询失败: {e}")
            return None, []

        tasks = [_fetch(k) for _, k in keys_to_check]
        results = await asyncio.gather(*tasks)

        lines: list[str] = []
        paged_multi_key = selected_index is None and len(all_keys) > 1
        pool_state = (
            {item["index"]: item for item in self._key_pool.get_summary()["keys"]}
            if self._key_pool is not None
            else {}
        )
        if paged_multi_key:
            total_pages = max(1, (len(all_keys) + page_size - 1) // page_size)
            lines.append(
                f"💰 MiniMax Key 额度（第 {page}/{total_pages} 页，"
                f"每页最多 {page_size} 个，共 {len(all_keys)} 个 Key）:"
            )

        for (ki, key), (raw_result, model_remains) in zip(keys_to_check, results):
            masked = key[:4] + "..." + key[-4:] if len(key) > 8 else "***"
            if paged_multi_key:
                lines.append("")
                lines.append(f"Key [{ki + 1}] {masked}:")
            else:
                lines.append(f"💰 Key [{ki + 1}] {masked} 额度:")
            state = pool_state.get(ki)
            if state is not None and not state["enabled"]:
                lines.append(f"  已停用：{state['disabled_reason'] or '原因未知'}")
            if (
                isinstance(raw_result, dict)
                and raw_result.get("kind") == "account_balance"
            ):
                lines.extend(_format_account_balance(raw_result))
            elif not model_remains:
                lines.append("查询失败或无额度信息。")
            else:
                for m in model_remains:
                    lines.append(f"- {m['model']}")
                    lines.extend(f"  {text}" for text in _format_model_quota_windows(m))
        if paged_multi_key:
            total_pages = max(1, (len(all_keys) + page_size - 1) // page_size)
            if page < total_pages:
                lines.append(f"\n下一页: /mmx quota page {page + 1}")
            if page > 1:
                lines.append(f"上一页: /mmx quota page {page - 1}")
        yield event.plain_result("\n".join(lines))
