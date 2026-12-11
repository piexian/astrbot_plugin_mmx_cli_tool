"""Minimal AstrBot test doubles; these tests do not load a running bot."""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _is_logger_name(name: str) -> bool:
    normalized = name.lower()
    return normalized in {"log", "logger"} or normalized.endswith(("logger", "_log"))


def validate_runtime_loggers(root: Path):
    """运行时代码的 logger 只能来自唯一白名单入口。"""
    files = [root / "main.py"]
    for directory in ("mmx", "tools"):
        files.extend(sorted((root / directory).rglob("*.py")))

    for path in files:
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        allowed = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "astrbot.api"
            and any(
                alias.name == "logger" and alias.asname is None
                for alias in node.names
            )
            for node in ast.walk(tree)
        )

        for node in ast.walk(tree):
            invalid = False
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if not _is_logger_name(alias.name) and not _is_logger_name(
                        alias.asname or ""
                    ):
                        continue
                    if (
                        isinstance(node, ast.ImportFrom)
                        and node.module == "astrbot.api"
                        and alias.name == "logger"
                        and alias.asname is None
                    ):
                        continue
                    invalid = True
                    break
            elif isinstance(node, ast.Name) and _is_logger_name(node.id):
                invalid = isinstance(node.ctx, ast.Store) or not allowed
            elif isinstance(node, ast.Attribute) and _is_logger_name(node.attr):
                invalid = True
            elif isinstance(node, ast.arg) and _is_logger_name(node.arg):
                invalid = True
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ) and _is_logger_name(node.name):
                invalid = True

            if invalid:
                relative = path.relative_to(root)
                raise AssertionError(
                    f"{relative}:{node.lineno} logger 入口不在白名单；"
                    "只允许 from astrbot.api import logger"
                )


validate_runtime_loggers(Path(__file__).resolve().parents[1])
test_logger = logging.getLogger("mmx-test")



class Tool:
    is_background_task = False

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class Component:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class File(Component):
    def __init__(self, name, file="", url=""):
        super().__init__(name=name, file_=file, url=url)

    async def get_file(self, allow_return_url=False):
        return self.url if allow_return_url and self.url else self.file_


class Record(Component):
    pass


class Reply(Component):
    pass


class Star:
    def __init__(self, context):
        self.context = context


class Event:
    def __init__(self, text="", messages=None):
        self.message_str = text
        self.messages = messages or []

    def get_messages(self):
        return self.messages

    def plain_result(self, text):
        return text

    def chain_result(self, chain):
        return chain

    def image_result(self, url):
        return url


class MediaCommandEvent(Event):
    def __init__(self, text):
        super().__init__(text)
        self.unified_msg_origin = f"fixture:FriendMessage:{text}"
        self.platform_meta = SimpleNamespace(support_proactive_message=False)
        self.stop_signal = asyncio.Event()
        self.background_task = None
        self.sent = []

    def get_platform_name(self):
        return "fixture"

    async def send(self, message):
        self.sent.append(message)


def decorator(*args, **kwargs):
    return lambda function: function


def command_group(*args):
    def wrap(function):
        function.command = decorator
        return function
    return wrap


class WebResponse:
    """astrbot.api.web 响应工厂的测试替身，记录内容便于断言。"""

    def __init__(
        self,
        content=None,
        status_code=200,
        *,
        path=None,
        filename=None,
        media_type=None,
        headers=None,
        stream=None,
    ):
        self.content = content
        self.status_code = status_code
        self.path = path
        self.filename = filename
        self.media_type = media_type
        self.headers = dict(headers or {})
        self.stream = stream


class UploadFile:
    """multipart 上传文件替身。"""

    def __init__(self, name, payload=b"image-bytes", *, error=None):
        self.filename = name
        self.payload = payload
        self.error = error
        self.saved = None

    async def save(self, destination, *, max_bytes=None):
        if self.error is not None:
            raise self.error
        if max_bytes is not None and len(self.payload) > max_bytes:
            raise OverflowError("upload too large")
        self.saved = Path(destination)
        self.saved.parent.mkdir(parents=True, exist_ok=True)
        self.saved.write_bytes(self.payload)
        return len(self.payload)


class WebRequest:
    """插件 Web API 处理函数读取的请求上下文替身。"""

    def __init__(self):
        self.query = {}
        self.body = {}
        self.uploads = {}
        self.username = "tester"

    def reset(self, *, query=None, body=None, uploads=None):
        self.query = dict(query or {})
        self.body = dict(body or {})
        self.uploads = dict(uploads or {})
        return self

    async def json(self, default=None):
        return self.body if isinstance(self.body, dict) else default

    async def files(self):
        return self.uploads


web_request = WebRequest()


def json_response(data=None, *, status_code=200, headers=None):
    return WebResponse(data, status_code, headers=headers)


def error_response(message, *, status_code=400, data=None, headers=None):
    return WebResponse(
        {"status": "error", "message": message, "data": data},
        status_code,
        headers=headers,
    )


def file_response(path, *, filename=None, content_type=None, headers=None):
    return WebResponse(
        None,
        200,
        path=str(path),
        filename=filename or Path(path).name,
        media_type=content_type,
        headers=headers,
    )


def stream_response(content, *, content_type="text/event-stream", status_code=200, headers=None):
    return WebResponse(
        None, status_code, media_type=content_type, headers=headers, stream=content
    )


class ServiceRecorder:
    """离线用例只记录提供方注册；服务发现由真实宿主用例验证。"""

    def __init__(self):
        self.registrations = []

    def provide(self, *registrations):
        self.registrations.extend(registrations)


class FakeAstrBotConfig(dict):
    """AstrBotConfig 桩：记录 save_config_async 调用次数。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.saved = 0

    async def save_config_async(self, replace_config=None, *, indent: int = 2) -> bool:
        if replace_config:
            self.update(replace_config)
        self.saved += 1
        return True


class WebApiContext:
    """支持 register_web_api / registered_web_apis 的 Context 替身。"""

    def __init__(self):
        self.service = ServiceRecorder()
        self.registered_web_apis = []
        self.llm_tools = []
        self._config = FakeAstrBotConfig(provider=[], provider_sources=[])
        self.provider_manager = SimpleNamespace(
            provider_sources_config=self._config["provider_sources"],
            provider_insts=[], inst_map={},
            load_provider=AsyncMock(), terminate_provider=AsyncMock(),
        )

    def get_config(self):
        return self._config

    def add_llm_tools(self, *tools):
        self.llm_tools.extend(tools)

    def register_web_api(self, route, view_handler, methods, desc):
        for index, api in enumerate(self.registered_web_apis):
            if api[0] == route and methods == api[2]:
                self.registered_web_apis[index] = (route, view_handler, methods, desc)
                return
        self.registered_web_apis.append((route, view_handler, methods, desc))

    def handler(self, route):
        for api in self.registered_web_apis:
            if api[0] == route:
                return api[1]
        raise KeyError(route)


class ProviderMetaStub:
    def __init__(self, id, model, type, provider_type=None):
        self.id = id
        self.model = model
        self.type = type
        self.provider_type = provider_type


class ProviderTypeStub:
    CHAT_COMPLETION = "chat_completion"


class AsyncAnthropicStub:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class AuthenticationErrorStub(Exception):
    pass


PROVIDER_ANTHROPIC_BEHAVIOR = {
    "text_chat": None,  # (callable | None)
    "text_chat_stream": None,
}


def make_provider_anthropic_stub():
    class ProviderAnthropicStub:
        def __init__(
            self, provider_config, provider_settings, *, use_api_key: bool = True
        ):
            self.provider_config = provider_config
            self.used_api_key = use_api_key
            api_base = str(provider_config.get("api_base", "") or "").strip()
            self.base_url = (api_base or "https://api.anthropic.com").rstrip("/")
            self.base_url = self.base_url.removesuffix("/v1")
            self.timeout = provider_config.get("timeout", 120)
            self.request_headers = {}
            self.custom_headers = self.request_headers
            self.captured_queries = []
            self.thinking_config = provider_config.get("anth_thinking_config", {})
            self.set_model(provider_config.get("model", "unknown"))

        def set_model(self, model_name):
            self.model_name = model_name

        def get_model(self):
            return self.model_name

        def _create_http_client(self, provider_config):
            return None

        def resolve_request_headers(self, **kwargs):
            return {}

        def _stub_extra_body(self):
            extra = self.provider_config.get("custom_extra_body")
            return dict(extra) if isinstance(extra, dict) else {}

        def _apply_thinking_config(self, payloads):
            thinking_type = self.thinking_config.get("type", "")
            if thinking_type == "adaptive":
                payloads["thinking"] = {"type": "adaptive"}
                effort = self.thinking_config.get("effort", "")
                output_cfg = dict(payloads.get("output_config", {}))
                if effort:
                    output_cfg["effort"] = effort
                if output_cfg:
                    payloads["output_config"] = output_cfg
            elif not thinking_type and self.thinking_config.get("budget"):
                payloads["thinking"] = {
                    "budget_tokens": self.thinking_config.get("budget"),
                    "type": "enabled",
                }

        async def _query(self, payloads, tools, **kwargs):
            self._apply_thinking_config(payloads)
            self.captured_queries.append(
                {
                    "payloads": payloads,
                    "extra_body": self._stub_extra_body(),
                    "tools": tools,
                    "kwargs": kwargs,
                }
            )
            return SimpleNamespace(content=[], id="stub", usage=None)

        async def _query_stream(self, payloads, tools, **kwargs):
            self._apply_thinking_config(payloads)
            self.captured_queries.append(
                {
                    "payloads": payloads,
                    "extra_body": self._stub_extra_body(),
                    "tools": tools,
                    "kwargs": kwargs,
                }
            )
            yield "chunk"

        async def terminate(self):
            await self.client.kwargs["http_client"].aclose()

        async def text_chat(self, *args, **kwargs):
            behavior = PROVIDER_ANTHROPIC_BEHAVIOR["text_chat"]
            if behavior is None:
                raise NotImplementedError
            return await behavior(*args, **kwargs)

        async def text_chat_stream(self, *args, **kwargs):
            behavior = PROVIDER_ANTHROPIC_BEHAVIOR["text_chat_stream"]
            if behavior is None:
                raise NotImplementedError
                yield  # pragma: no cover
            async for chunk in behavior(*args, **kwargs):
                yield chunk

    return ProviderAnthropicStub


@contextmanager
def provider_stubs():
    """补齐 llm_provider 依赖的 astrbot/anthropic 模块桩。"""
    entities = ModuleType("astrbot.core.provider.entities")
    entities.ProviderMeta = ProviderMetaStub
    entities.ProviderType = ProviderTypeStub
    sources_pkg = ModuleType("astrbot.core.provider.sources")
    anthropic_source = ModuleType("astrbot.core.provider.sources.anthropic_source")
    anthropic_source.ProviderAnthropic = make_provider_anthropic_stub()
    register_mod = ModuleType("astrbot.core.provider.register")
    register_mod.provider_cls_map = {}
    register_mod.provider_registry = []

    def _fake_register_adapter(
        type_name,
        desc,
        provider_type=None,
        default_config_tmpl=None,
        provider_display_name=None,
    ):
        def decorator(cls):
            if default_config_tmpl is not None:
                default_config_tmpl.setdefault("type", type_name)
            meta = SimpleNamespace(
                cls_type=cls,
                type=type_name,
                desc=desc,
                default_config_tmpl=default_config_tmpl,
                provider_display_name=provider_display_name,
            )
            register_mod.provider_registry.append(meta)
            register_mod.provider_cls_map[type_name] = meta
            return cls

        return decorator

    register_mod.register_provider_adapter = _fake_register_adapter
    anthropic_mod = ModuleType("anthropic")
    anthropic_mod.AsyncAnthropic = AsyncAnthropicStub
    anthropic_mod.AuthenticationError = AuthenticationErrorStub
    anthropic_base_client = ModuleType("anthropic._base_client")
    anthropic_base_client.httpx = httpx
    anthropic_mod._base_client = anthropic_base_client
    names = (
        "astrbot",
        "astrbot.api",
        "astrbot.core",
        "astrbot.core.provider",
    )
    modules = {name: ModuleType(name) for name in names}
    modules["astrbot.api"].logger = test_logger
    modules.update(
        {
            "astrbot.core.provider.entities": entities,
            "astrbot.core.provider.sources": sources_pkg,
            "astrbot.core.provider.sources.anthropic_source": anthropic_source,
            "astrbot.core.provider.register": register_mod,
            "anthropic": anthropic_mod,
            "anthropic._base_client": anthropic_base_client,
        }
    )
    saved_behavior = dict(PROVIDER_ANTHROPIC_BEHAVIOR)
    try:
        with patch.dict(sys.modules, modules):
            sys.modules.pop("astrbot_plugin_mmx_cli_tool.mmx.llm_provider", None)
            import astrbot_plugin_mmx_cli_tool.mmx.llm_provider as llm_provider

            yield llm_provider, anthropic_source.ProviderAnthropic
    finally:
        PROVIDER_ANTHROPIC_BEHAVIOR.clear()
        PROVIDER_ANTHROPIC_BEHAVIOR.update(saved_behavior)
        sys.modules.pop("astrbot_plugin_mmx_cli_tool.mmx.llm_provider", None)


@contextmanager
def plugin_modules(root: Path):
    names = (
        "astrbot", "astrbot.api", "astrbot.api.star", "astrbot.api.event", "astrbot.api.util", "astrbot.core",
        "astrbot.core.agent", "astrbot.core.agent.run_context", "astrbot.core.agent.tool",
        "astrbot.core.astr_agent_context", "astrbot.core.message",
        "astrbot.core.resource_settings",
        "astrbot.api.web",
        "astrbot.core.message.components", "astrbot.core.utils", "astrbot.core.utils.astrbot_path",
        "astrbot.core.utils.io", "astrbot.core.utils.quoted_message_parser",
        "astrbot.core.utils.active_event_registry",
    )
    modules = {name: ModuleType(name) for name in names}
    api = modules["astrbot.api"]
    api.FunctionTool = Tool
    api.logger = test_logger
    api.AstrBotConfig = FakeAstrBotConfig
    api.star = modules["astrbot.api.star"]
    api.star.Star, api.star.Context = Star, WebApiContext
    api.star.service_contract = decorator

    def get_data_dir(plugin_name):
        path = root / "plugin_data" / plugin_name
        path.mkdir(parents=True, exist_ok=True)
        return path

    api.star.StarTools = SimpleNamespace(get_data_dir=get_data_dir)
    modules["astrbot.api.event"].AstrMessageEvent = Event
    modules["astrbot.api.event"].MessageChain = object
    modules["astrbot.core.utils.active_event_registry"].active_event_registry = SimpleNamespace(
        get_background_stop_signal=lambda event: event.stop_signal,
        register_background_task=lambda event, task: setattr(event, "background_task", task),
    )
    modules["astrbot.api.event"].filter = SimpleNamespace(
        command_group=command_group, permission_type=decorator,
        on_using_llm_tool=decorator,
        PermissionType=SimpleNamespace(ADMIN="admin"),
    )
    api_util = modules["astrbot.api.util"]
    api_util.SessionController = object
    api_util.SessionWaiter = object
    api_util.session_waiter = lambda *a, **k: decorator
    modules["astrbot.core.agent.run_context"].ContextWrapper = object
    modules["astrbot.core.agent.tool"].ToolExecResult = str
    modules["astrbot.core.resource_settings"].tool_ref = lambda tool: tool.resource_ref
    modules["astrbot.core.astr_agent_context"].AstrAgentContext = object
    components = modules["astrbot.core.message.components"]
    components.Record, components.File, components.Reply = Record, File, Reply
    components.Video, components.Image = Component, Component
    paths = modules["astrbot.core.utils.astrbot_path"]
    modules["astrbot.core.utils.io"].download_image_by_url = AsyncMock(side_effect=OSError("offline"))
    modules["astrbot.core.utils.quoted_message_parser"].extract_quoted_message_images = AsyncMock(return_value=[])
    paths.get_astrbot_temp_path = lambda: str(root / "temp")
    web = modules["astrbot.api.web"]
    web.request = web_request
    web.json_response = json_response
    web.error_response = error_response
    web.file_response = file_response
    web.stream_response = stream_response
    web_request.reset()
    with ExitStack() as stack:
        if "astrbot.core.provider.register" not in sys.modules:
            stack.enter_context(provider_stubs())
        stack.enter_context(patch.dict(sys.modules, modules))
        main = importlib.import_module("astrbot_plugin_mmx_cli_tool.main")
        tools = importlib.import_module("astrbot_plugin_mmx_cli_tool.tools")
        yield main, tools
