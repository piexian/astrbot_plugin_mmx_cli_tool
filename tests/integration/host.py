"""在临时根目录加载真实 AstrBot，按用例隔离注册表和插件数据。"""

import asyncio
import atexit
import os
import tempfile
import uuid
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from tests.offline import OfflineAsyncTestCase, forbid_external_network

# AstrBot 在首次导入时固定数据库和配置路径。
_workspace = tempfile.TemporaryDirectory()
atexit.register(_workspace.cleanup)
ROOT = Path(_workspace.name)
ENV = {"ASTRBOT_RELOAD": "0", "ASTRBOT_DISABLE_METRICS": "1", "HOME": str(ROOT), "USERPROFILE": str(ROOT)}
with forbid_external_network(), chdir(ROOT), patch.dict(os.environ, ENV, ASTRBOT_ROOT=str(ROOT)):
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api import AstrBotConfig
    from astrbot.api.star import Context
    from astrbot.core import db_helper
    from astrbot.core.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
    from astrbot.core.provider.manager import ProviderManager
    from astrbot.core.provider.register import provider_cls_map, provider_registry
    from astrbot.core.star.star import StarMetadata, star_map
    from astrbot.core.utils.active_event_registry import ActiveEventRegistry, active_event_registry
    from astrbot.core.utils.plugin_scope import plugin_scope
    from astrbot_plugin_mmx_cli_tool import main as main, tools as tools
    from astrbot_plugin_mmx_cli_tool.mmx import llm_provider


def event(text="", messages=None):
    msg = AstrBotMessage()
    msg.sender = MessageMember("fixture", "fixture")
    msg.type = MessageType.FRIEND_MESSAGE
    msg.message_str = text
    msg.message = messages or []
    msg.message_id = "fixture"
    platform = PlatformMetadata("fixture", "test", "fixture", support_proactive_message=False)
    result = AstrMessageEvent(text, msg, platform, text or "fixture")
    result.send = AsyncMock()
    return result


async def delivery(source):
    tasks = active_event_registry._background_tasks[source.unified_msg_origin]
    task, = tasks
    await task
    source.send.assert_awaited_once()
    return source.send.await_args.args[0]


def new_context(config=None, *, platforms=None):
    if config is None:
        path = Path(os.environ["ASTRBOT_ROOT"]) / f"host-{uuid.uuid4().hex}.json"
        config = AstrBotConfig(str(path), default_config={
            "provider": [], "provider_sources": [], "provider_settings": {},
        })
    manager = SimpleNamespace(confs={"default": config}, get_conf=lambda umo: config)
    providers = ProviderManager(manager, db_helper, SimpleNamespace(default_persona=""))
    providers.llm_tools = FunctionToolManager()
    context = Context(
        event_queue=asyncio.Queue(), config=config, db=db_helper, provider_manager=providers,
        platform_manager=SimpleNamespace(platform_insts=platforms or []), astrbot_config_mgr=manager,
        conversation_manager=None, message_history_manager=None, persona_manager=None,
        knowledge_base_manager=None, cron_manager=None,
    )
    context.registered_web_apis = []
    return context


class HostCase(OfflineAsyncTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(patch.dict(os.environ, ENV, ASTRBOT_ROOT=str(ROOT)))
        cls.enterClassContext(chdir(ROOT))

        unexpected = []
        init = httpx.AsyncClient.__init__

        def reject(request):
            unexpected.append(request.url.host)
            raise AssertionError(f"未配置模拟响应：{request.url.host}")

        def offline_client(client, **kwargs):
            if kwargs.get("transport") is None:
                kwargs["transport"] = httpx.MockTransport(reject)
            init(client, **kwargs)

        def check_requests():
            if unexpected:
                raise AssertionError(f"未配置模拟响应：{unexpected}")

        cls.addClassCleanup(check_requests)
        cls.enterClassContext(patch.object(httpx.AsyncClient, "__init__", offline_client))

    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.enterContext(patch.dict(os.environ, ASTRBOT_ROOT=str(self.root)))
        self.enterContext(patch.dict(star_map))
        self.enterContext(patch.dict(provider_cls_map))
        self.addCleanup(provider_registry.__setitem__, slice(None), provider_registry.copy())
        self.enterContext(patch.dict(vars(active_event_registry), vars(ActiveEventRegistry())))
        self.addAsyncCleanup(self._drain_background)
        self.addCleanup(llm_provider.set_http_observer, None)
        self.owners = {}
        self.addCleanup(llm_provider.clear_token_source)
        self.addCleanup(llm_provider.unregister_provider_adapter_type)

    async def _drain_background(self):
        tasks = [task for group in active_event_registry._background_tasks.values() for task in group]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            self.fail(f"卸载后仍有 {len(tasks)} 个后台任务")

    async def initialize(self, plugin):
        owner = StarMetadata(author="piexian", name="astrbot_plugin_mmx_cli_tool", star_cls=plugin)
        registry = plugin.context.service
        self.addAsyncCleanup(plugin.terminate)
        self.addCleanup(registry._remove, owner)
        with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
            await plugin.initialize()
        self.owners[plugin] = owner

    def unpublish(self, plugin):
        plugin.context.service._remove(self.owners.pop(plugin))


class DatabaseCase(HostCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not Path(db_helper.db_path).resolve().is_relative_to(ROOT):
            raise RuntimeError("宿主测试数据库必须在临时目录内")
        cls.db = db_helper
        cls.addClassCleanup(lambda: asyncio.run(cls.db.engine.dispose()))
        if not cls.db.inited:
            asyncio.run(cls.db.initialize())


class ChatCase(DatabaseCase):
    def setUp(self):
        super().setUp()
        from astrbot.core.db.chat_usage_writer import ChatUsageWriter

        writer = ChatUsageWriter(self.db)
        self.enterContext(patch.object(self.db, "chat_usage_writer", writer))
        self.addAsyncCleanup(self._finish_requests, writer)

    async def _finish_requests(self, writer):
        from astrbot.core.db.po import ChatRequestStat

        await writer.close()
        async with self.db.engine.begin() as conn:
            await conn.execute(ChatRequestStat.__table__.delete())
