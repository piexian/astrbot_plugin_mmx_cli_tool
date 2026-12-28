"""在独立进程和临时根目录中验证 AstrBot 原生服务，不启动机器人或连接账号。"""

import asyncio
import inspect
import os
import sys
import tempfile
from tests.offline import OfflineAsyncTestCase
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class DiscoveryTests(OfflineAsyncTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.checkout = Path(__file__).resolve().parents[1]
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.enterClassContext(chdir(cls.root))
        cls.enterClassContext(patch.dict(os.environ, ASTRBOT_ROOT=str(cls.root), ASTRBOT_RELOAD="0"))
        cls.enterClassContext(patch.object(sys, "path", [str(cls.checkout.parent), *sys.path]))

    async def asyncSetUp(self):
        from astrbot.api.star import Context
        from astrbot.core import astrbot_config
        from astrbot.core.provider.manager import ProviderManager
        from astrbot.core.star.star_manager import PluginManager

        self.providers = ProviderManager(
            SimpleNamespace(confs={"default": astrbot_config}), None, SimpleNamespace(default_persona="")
        )

        self.context = Context(
            event_queue=asyncio.Queue(), config=astrbot_config, db=None,
            provider_manager=self.providers,
            platform_manager=None, conversation_manager=None, message_history_manager=None,
            persona_manager=None, astrbot_config_mgr=None, knowledge_base_manager=None, cron_manager=None,
        )
        self.manager = PluginManager(self.context, astrbot_config)
        self.ids = "piexian/astrbot_plugin_mmx_cli_tool", "minimax"

    def new_provider(self, keys):
        from astrbot.core.utils.plugin_scope import plugin_scope
        from astrbot_plugin_mmx_cli_tool.main import Main

        owner = self.manager._load_plugin_metadata(str(self.checkout))
        self.assertEqual(self.ids[0], owner.plugin_id)
        self.assertEqual([], owner.services)
        owner.star_cls_type = Main
        with plugin_scope(owner.plugin_id):
            owner.star_cls = Main(self.context, {"api_key": keys, "auto_create_provider_source": False})
        self.assertEqual(self.root / "data/plugin_data/astrbot_plugin_mmx_cli_tool", owner.star_cls._plugin_data_dir)
        self.assertEqual(self.root / "data/temp", owner.star_cls._cache_dir)
        self.assertTrue(owner.star_cls._plugin_data_dir.is_dir())
        self.assertTrue(owner.star_cls._cache_dir.is_dir())
        self.addAsyncCleanup(self.manager._terminate_plugin, owner)
        return owner

    async def load_native_model(self):
        config = self.context.get_config()
        source = {
            "id": "test-source", "type": "minimax_code", "provider_type": "chat_completion",
            "enable": True, "key": [],
        }
        model = {
            "id": "test-model", "provider_source_id": source["id"],
            "model": "MiniMax-M3", "enable": True,
        }
        for entries, entry in ((config["provider_sources"], source), (config["provider"], model)):
            entries.append(entry)
            self.addCleanup(entries.remove, entry)
        await self.providers.load_provider(model)
        return self.providers.inst_map[model["id"]]

    async def test_foreign_adapter_blocks_publication_without_losing_its_instance(self):
        from astrbot.core.provider.register import provider_cls_map, provider_registry, register_provider_adapter
        from astrbot.core.utils.plugin_scope import plugin_scope
        from astrbot_plugin_mmx_cli_tool.mmx import llm_provider as adapter

        kind = adapter.PROVIDER_TYPE

        @register_provider_adapter(kind, "foreign adapter")
        class OtherProvider(adapter.MiniMaxCodeProvider):
            pass

        meta = provider_cls_map[kind]
        self.addCleanup(provider_cls_map.pop, kind, None)
        self.addCleanup(provider_registry.remove, meta)
        foreign = await self.load_native_model()
        self.addAsyncCleanup(self.providers.terminate_provider, "test-model")
        self.assertIs(type(foreign), OtherProvider)
        with self.assertRaisesRegex(ValueError, kind):
            adapter.register_provider_adapter_type()
        adapter.unregister_provider_adapter_type()
        owner = self.new_provider([])
        registry = self.context.service
        with self.assertRaisesRegex(ValueError, kind):
            with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
                await owner.star_cls.initialize()
        await owner.star_cls.terminate()
        self.assertFalse(registry.probe(*self.ids))
        self.assertIs(provider_cls_map[kind], meta)
        self.assertIs(next(m for m in provider_registry if m.type == kind), meta)
        self.assertIs(self.providers.inst_map["test-model"], foreign)
        self.assertEqual(self.providers.provider_insts, [foreign])
        self.assertIs(self.providers.curr_provider_inst, foreign)
        self.assertFalse(foreign.client.is_closed())

    async def test_takeover_while_old_native_model_is_closing(self):
        from astrbot.core.utils.plugin_scope import plugin_scope
        from astrbot_plugin_mmx_cli_tool.mmx import llm_provider as adapter

        registry = self.context.service
        old = self.new_provider([])
        with self.assertRaisesRegex(RuntimeError, "aborted load"):
            with plugin_scope(old.plugin_id), registry._lifecycle(old):
                await old.star_cls.initialize()
                raise RuntimeError("aborted load")
        first = await self.load_native_model()
        closing, resume = asyncio.Event(), asyncio.Event()
        terminate = first.terminate

        async def delayed_close():
            closing.set()
            await resume.wait()
            await terminate()

        with patch.object(first, "terminate", delayed_close):
            unloading = asyncio.create_task(old.star_cls.terminate())
            try:
                await asyncio.wait_for(closing.wait(), 2)
                new = self.new_provider([])
                with plugin_scope(new.plugin_id), registry._lifecycle(new):
                    await new.star_cls.initialize()
                second = self.providers.inst_map["test-model"]
            finally:
                resume.set()
                await unloading
        self.assertTrue(first.client.is_closed())
        self.assertFalse(second.client.is_closed())
        self.assertIs(self.providers.inst_map["test-model"], second)
        self.assertEqual(self.providers.provider_insts, [second])
        self.assertIs(self.providers.curr_provider_inst, second)
        self.assertTrue(adapter.owns_provider_adapter_type(new.star_cls))
        self.assertTrue(registry.probe(*self.ids))
        await self.manager._terminate_plugin(new)
        self.assertTrue(second.client.is_closed())
        self.assertNotIn("test-model", self.providers.inst_map)

    async def test_native_publication_acquisition_loss_and_reload(self):
        from astrbot.api.star import ServiceRequirement, ServiceUnavailableError, requires_services
        from astrbot.core.star.star import StarMetadata
        from astrbot.core.utils.plugin_scope import plugin_scope
        from astrbot_plugin_mmx_cli_tool.service_protocol import MiniMaxProtocol

        manager, registry = self.manager, self.context.service
        ids = self.ids
        provider_id, _ = ids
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

        failed = self.new_provider([])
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

        owner = self.new_provider([])
        with plugin_scope(provider_id), registry._lifecycle(owner):
            await owner.star_cls.initialize()
            self.assertFalse(registry.probe(*ids))
        self.assertEqual([self.ids[1]], owner.services)
        await asyncio.wait_for(ready.wait(), 2)
        handle = await registry.require(*ids, timeout=0)
        self.assertIs(consumer.minimax, handle)
        methods = [name for name, fn in vars(MiniMaxProtocol).items() if inspect.iscoroutinefunction(fn)]
        self.assertCountEqual(methods, {
            "get_status", "capabilities", "wait_ready", "generate_image", "search_images",
            "reverse_search_image", "generate_video", "get_video_task", "wait_video_task",
            "download_video", "synthesize_speech", "list_voices", "transcribe", "generate_music",
            "generate_sound_effect", "search", "describe_image", "get_quota", "upload_file",
            "list_files", "delete_file",
        })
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
        replacement = self.new_provider(["offline-placeholder"])
        with plugin_scope(provider_id), registry._lifecycle(replacement):
            await replacement.star_cls.initialize()
        self.assertEqual([self.ids[1]], replacement.services)
        await asyncio.wait_for(ready.wait(), 2)
        fresh = await consumer.minimax.wait_ready(0)
        self.assertTrue(fresh["ready"])
        self.assertNotEqual(status["instance_id"], fresh["instance_id"])
        with self.assertRaises(ServiceUnavailableError):
            await bound_status()
