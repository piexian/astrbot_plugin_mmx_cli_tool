"""在独立进程和临时根目录中验证 AstrBot 原生服务，不启动机器人或连接账号。"""

import asyncio
import inspect
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_publication_acquisition_loss_and_reload(self):
        checkout = Path(__file__).resolve().parents[1]
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.dict(os.environ, ASTRBOT_ROOT=str(root), ASTRBOT_RELOAD="0"))
        self.enterContext(patch.object(sys, "path", [str(checkout.parent), *sys.path]))

        from astrbot.api.star import Context, ServiceRequirement, ServiceUnavailableError, requires_services
        from astrbot.core import astrbot_config
        from astrbot.core.provider.func_tool_manager import FunctionToolManager
        from astrbot.core.star.star import StarMetadata
        from astrbot.core.star.star_manager import PluginManager
        from astrbot.core.utils.plugin_scope import plugin_scope
        from astrbot_plugin_mmx_cli_tool.main import Main
        from astrbot_plugin_mmx_cli_tool.service_protocol import MiniMaxProtocol

        context = Context(
            event_queue=asyncio.Queue(), config=astrbot_config, db=None,
            provider_manager=SimpleNamespace(llm_tools=FunctionToolManager(), provider_insts=[], inst_map={}),
            platform_manager=None, conversation_manager=None, message_history_manager=None,
            persona_manager=None, astrbot_config_mgr=None, knowledge_base_manager=None, cron_manager=None,
        )
        manager = PluginManager(context, astrbot_config)
        registry = context.service
        provider_id, service_id = "piexian/astrbot_plugin_mmx_cli_tool", "minimax"
        ids = provider_id, service_id
        ready, lost = asyncio.Event(), asyncio.Event()

        @requires_services([ServiceRequirement("minimax", *ids)])
        class Consumer:
            async def on_services_ready(self):
                ready.set()

            async def on_services_lost(self):
                lost.set()

        consumer = Consumer()
        consumer_meta = StarMetadata(author="example", name="consumer")
        with plugin_scope(consumer_meta.plugin_id), registry._lifecycle(consumer_meta):
            registry.attach(consumer)
        self.addAsyncCleanup(manager._terminate_plugin, consumer_meta)

        def new_provider(keys):
            owner = manager._load_plugin_metadata(str(checkout))
            self.assertEqual(provider_id, owner.plugin_id)
            self.assertEqual([service_id], owner.services)
            owner.star_cls_type = Main
            with plugin_scope(owner.plugin_id):
                owner.star_cls = Main(context, {"api_key": keys, "auto_create_provider_source": False})
            self.assertTrue(owner.star_cls._plugin_data_dir.is_relative_to(root))
            self.addAsyncCleanup(manager._terminate_plugin, owner)
            return owner

        failed = new_provider([])
        with self.assertRaisesRegex(RuntimeError, "initialization failed"):
            with plugin_scope(provider_id), registry._lifecycle(failed):
                await failed.star_cls.initialize()
                self.assertFalse(registry.probe(*ids))
                raise RuntimeError("initialization failed")
        self.assertFalse(registry.probe(*ids))
        self.assertFalse(hasattr(consumer, "minimax"))
        with self.assertRaises(ServiceUnavailableError):
            await registry.require(*ids, timeout=0)
        await manager._terminate_plugin(failed)

        owner = new_provider([])
        with plugin_scope(provider_id), registry._lifecycle(owner):
            await owner.star_cls.initialize()
            self.assertFalse(registry.probe(*ids))
        await asyncio.wait_for(ready.wait(), 2)
        handle = await registry.require(*ids, timeout=0)
        self.assertIs(consumer.minimax, handle)
        methods = [name for name, fn in vars(MiniMaxProtocol).items() if inspect.iscoroutinefunction(fn)]
        self.assertEqual(21, len(methods))
        self.assertTrue(all(inspect.iscoroutinefunction(getattr(handle, name)) for name in methods))
        for name in ("_plugin", "_client", "_token_store", "_begin_close", "resolve_image_url"):
            self.assertFalse(hasattr(handle, name))
        bound_status = handle.get_status
        status = await bound_status()
        self.assertEqual("missing_api_key", status["reason"])
        self.assertIn("audio.sound_effect", (await consumer.minimax.capabilities())["features"])
        with self.assertRaises(TimeoutError):
            await handle.wait_ready(0)
        waiter = asyncio.create_task(handle.wait_ready())
        await asyncio.sleep(0)
        await manager._terminate_plugin(owner)
        await asyncio.wait_for(lost.wait(), 2)
        self.assertFalse(hasattr(consumer, "minimax"))
        with self.assertRaisesRegex(RuntimeError, "service_closed"):
            await waiter
        self.assertFalse(registry.probe(*ids))
        for query in (bound_status, handle.capabilities):
            with self.assertRaises(ServiceUnavailableError):
                await query()

        ready.clear()
        replacement = new_provider(["offline-placeholder"])
        with plugin_scope(provider_id), registry._lifecycle(replacement):
            await replacement.star_cls.initialize()
        await asyncio.wait_for(ready.wait(), 2)
        fresh = await consumer.minimax.wait_ready(0)
        self.assertTrue(fresh["ready"])
        self.assertNotEqual(status["instance_id"], fresh["instance_id"])
        with self.assertRaises(ServiceUnavailableError):
            await bound_status()
