"""在正式 AstrBot 配置和管理器中检查供应商生命周期。"""

import sys
from importlib.util import module_from_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from tests.integration.catalog import catalog_transport, public_catalog
from tests.integration.host import HostCase, llm_provider, main, new_context
from astrbot_plugin_mmx_cli_tool.mmx.oauth import OAuthToken


def provider_context():
    context = new_context()
    manager = context.provider_manager
    manager.load_provider = AsyncMock(wraps=manager.load_provider)
    config = context.get_config()
    object.__setattr__(config, "save_config_async", AsyncMock(wraps=config.save_config_async))
    return context, config, manager


class PluginRegistrationTests(HostCase):
    async def test_adapter_registration_failure_prevents_service_publication(self):
        context = new_context()
        plugin = main.Main(context, {})
        with patch.object(llm_provider, "register_provider_adapter", side_effect=ValueError("invalid adapter")):
            with self.assertRaisesRegex(ValueError, "invalid adapter"):
                await self.initialize(plugin)
        self.assertFalse(plugin._started)
        self.assertTrue(plugin._client._client.is_closed)
        self.assertFalse(context.service.probe("piexian/astrbot_plugin_mmx_cli_tool", "minimax"))
        self.assertEqual(context.registered_web_apis, [])

    async def test_failure_before_registration_preserves_running_owner(self):
        context, _, manager = provider_context()
        active = main.Main(context, {})
        await self.initialize(active)
        await manager.load_provider({"id": "active-model", "type": "minimax_code", "enable": True, "model": "MiniMax-M3"})
        native = manager.inst_map["active-model"]
        metadata = llm_provider.provider_cls_map[llm_provider.PROVIDER_TYPE]
        routes = list(context.registered_web_apis)
        services = await context.service.require("piexian/astrbot_plugin_mmx_cli_tool", "minimax", timeout=0)

        failed = main.Main(context, {})
        with patch.object(failed, "_sync_login_key", side_effect=RuntimeError("before register")):
            with self.assertRaisesRegex(RuntimeError, "before register"):
                await self.initialize(failed)
        await failed.terminate()
        self.assertIs(manager.inst_map["active-model"], native)
        self.assertEqual(manager.provider_insts, [native])
        self.assertFalse(getattr(manager, main._PROVIDER_HOT_FLAG, False))
        self.assertIs(llm_provider.provider_cls_map[llm_provider.PROVIDER_TYPE], metadata)
        self.assertEqual(llm_provider._module_token_getter, active._provider_token)
        self.assertEqual(llm_provider._module_http_observer, active._web_api.runtime_logs.record_http)
        self.assertEqual(context.registered_web_apis, routes)
        self.assertIs(await context.service.require("piexian/astrbot_plugin_mmx_cli_tool", "minimax", timeout=0), services)

    async def test_late_terminate_preserves_replacement_and_foreign_instance(self):
        context, config, manager = provider_context()
        config["provider_sources"].append({"id": llm_provider.PROVIDER_ID, "type": "other"})
        old = main.Main(context, {"api_key": ["k"]})
        old._token_store.save(OAuthToken("offline", "r", 9e9, login_epoch="epoch"))
        await self.initialize(old)
        old_runtime = old._llm_provider
        old_runtime.terminate = AsyncMock(wraps=old_runtime.terminate)
        foreign = SimpleNamespace(
            provider_config={"type": llm_provider.PROVIDER_TYPE, "id": "foreign"},
            terminate=AsyncMock(),
        )
        manager.inst_map["foreign"] = foreign
        manager.provider_insts.append(foreign)

        new = main.Main(context, {"api_key": ["k"]})
        self.unpublish(old)
        await self.initialize(new)
        await manager.load_provider({"id": "new-model", "type": "minimax_code", "enable": True, "model": "MiniMax-M3"})
        native = manager.inst_map["new-model"]
        await old.terminate()
        old_runtime.terminate.assert_awaited_once()
        self.assertIsNot(new._llm_provider, old_runtime)
        self.assertIs(manager.inst_map[llm_provider.PROVIDER_ID], new._llm_provider)
        self.assertIs(manager.inst_map["new-model"], native)
        self.assertTrue(llm_provider.owns_provider_adapter_type(new))
        self.assertEqual(llm_provider._module_token_getter, new._provider_token)
        self.assertEqual(llm_provider._module_http_observer, new._web_api.runtime_logs.record_http)
        self.assertTrue(all(route[1].__self__ is new._web_api for route in context.registered_web_apis))
        self.assertFalse(getattr(manager, main._PROVIDER_HOT_FLAG, False))
        await new.terminate()
        self.assertEqual(manager.inst_map, {"foreign": foreign})
        self.assertEqual(manager.provider_insts, [foreign])
        foreign.terminate.assert_not_awaited()
        self.assertTrue(getattr(manager, main._PROVIDER_HOT_FLAG, False))
        self.assertNotIn(llm_provider.PROVIDER_TYPE, llm_provider.provider_cls_map)
        self.assertIsNone(llm_provider._module_http_observer)

    async def test_foreign_runtime_id_survives_failed_fallback(self):
        context, config, manager = provider_context()
        pid = llm_provider.PROVIDER_ID
        config["provider_sources"].append({"id": pid, "type": "other"})
        foreign = SimpleNamespace(provider_config={"id": pid, "type": "other"}, terminate=AsyncMock())
        manager.provider_insts.append(foreign)
        manager.inst_map[pid] = foreign
        plugin = main.Main(context, {"api_key": ["k"]})
        plugin._token_store.save(OAuthToken("offline", "r", 9e9, login_epoch="epoch"))
        with self.assertRaisesRegex(ValueError, pid):
            await self.initialize(plugin)
        self.assertFalse(context.service.probe("piexian/astrbot_plugin_mmx_cli_tool", "minimax"))
        self.assertEqual(manager.provider_insts, [foreign])
        self.assertIs(manager.inst_map[pid], foreign)
        foreign.terminate.assert_not_awaited()
        self.assertNotIn(llm_provider.PROVIDER_TYPE, llm_provider.provider_cls_map)

    async def test_register_and_unregister_lifecycle(self):
        context, config, manager = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        # 未登录时不注册
        self.assertFalse(await plugin._register_llm_provider())
        self.assertEqual(manager.provider_insts, [])

        # 登录后注册进 insts 与 inst_map
        plugin._token_store.save(
            OAuthToken(
                access_token="a",
                refresh_token="r",
                expires_at=9e9,
                region="cn",
            )
        )
        self.assertTrue(await plugin._register_llm_provider())
        self.assertEqual(len(manager.provider_insts), 1)
        epoch = plugin._token_store.load().login_epoch
        self.assertRegex(epoch, r"^[0-9a-f]{32}$")
        self.assertEqual(plugin._provider_credentials(), ("a", epoch))
        self.assertEqual(plugin._llm_provider._credentials(), ("a", epoch))
        self.assertIs(
            manager.inst_map["mmx_minimax_code"], plugin._llm_provider
        )

        # 幂等：重复注册不叠加
        self.assertTrue(await plugin._register_llm_provider())
        self.assertEqual(len(manager.provider_insts), 1)

        # 注销（terminate 也会走同一路径）
        await plugin._unregister_llm_provider()
        self.assertEqual(manager.provider_insts, [])
        self.assertNotIn("mmx_minimax_code", manager.inst_map)

    async def test_runtime_provider_switches_account_and_region(self):
        context, config, manager = provider_context()
        config["provider_sources"].append(
            {
                "id": "mmx_minimax_code",
                "api_base": "http://foreign",
                "type": "openai_chat_completion",
            }
        )
        plugin = main.Main(context, {"api_key": ["k"]})
        plugin._token_store.save(
            OAuthToken("a", "r", 9e9, region="cn", login_epoch="login-cn")
        )
        await self.initialize(plugin)
        first = plugin._llm_provider
        first.terminate = AsyncMock(wraps=first.terminate)

        plugin._token_store.save(
            OAuthToken(
                "a2", "r2", 9e9, region="cn", login_epoch="login-cn"
            )
        )
        self.assertTrue(await plugin._register_llm_provider())
        self.assertIs(plugin._llm_provider, first)

        plugin._token_store.save(
            OAuthToken(
                "b", "r3", 9e9, region="global", login_epoch="login-global"
            )
        )
        self.assertTrue(await plugin._register_llm_provider())
        second = plugin._llm_provider
        self.assertIsNot(second, first)
        self.assertEqual(second._region, "global")
        self.assertEqual(
            second.base_url, "https://code.minimax.io/mavis/api/v1/llm"
        )
        self.assertEqual(manager.provider_insts, [second])
        self.assertIs(manager.inst_map["mmx_minimax_code"], second)
        first.terminate.assert_awaited_once()

    async def test_model_catalog_refreshes_expired_oauth_and_never_uses_static_key(self):
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["static-key"]})
        await self.initialize(plugin)
        configured = llm_provider.MiniMaxCodeProvider()
        self.addAsyncCleanup(configured.terminate)
        calls = []

        def handler(request):
            auth = request.headers.get("Authorization")
            calls.append(auth)
            name = "member" if auth else "public"
            return httpx.Response(200, json=public_catalog({name: {}}))

        self.enterContext(catalog_transport(llm_provider, handler))
        self.assertEqual(await configured.get_models(), ["public"])
        plugin._token_store.save(OAuthToken("old", "r", 0, login_epoch="login"))
        refreshed = OAuthToken("fresh", "r2", 9e9, login_epoch="login")
        plugin._oauth.refresh = AsyncMock(return_value=refreshed)
        self.assertEqual(await configured.get_models(), ["member"])
        plugin._oauth.refresh.assert_awaited_once_with("r", "cn", login_epoch="login")
        self.assertEqual(plugin._token_store.load(), refreshed)

        await plugin._register_llm_provider()
        self.assertEqual(await plugin._llm_provider.get_models(), ["member"])
        self.assertEqual(calls, [None, "Bearer fresh"])

    async def test_initialize_migrates_legacy_login_epoch(self):
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        plugin._token_store.save(OAuthToken("a", "r", expires_at=9e9))
        await self.initialize(plugin)
        token, epoch = plugin._provider_credentials()
        self.assertEqual(token, "a")
        self.assertRegex(epoch, r"^[0-9a-f]{32}$")
        self.assertEqual(plugin._provider_credentials()[1], epoch)
        self.assertEqual(plugin._token_store.load().login_epoch, epoch)

    async def test_auto_signin_claims_once_per_day(self):
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        plugin._token_store.save(
            OAuthToken(
                access_token="a",
                refresh_token="r",
                expires_at=9e9,
                region="cn",
            )
        )
        plugin._account.signin_claim = AsyncMock(
            return_value={"day_no": 2, "points": 10}
        )
        await plugin._auto_signin_once()
        await plugin._auto_signin_once()  # 同一天只调用一次
        plugin._account.signin_claim.assert_awaited_once()

        # 未登录时不签到
        plugin._signin_claimed_day = ""
        plugin._token_store.clear()
        await plugin._auto_signin_once()
        plugin._account.signin_claim.assert_awaited_once()


class ProviderSourceTests(HostCase):
    async def test_fresh_write_and_idempotent(self):
        context, config, manager = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        # 冷启动：写入配置但不即时加载（交给 AstrBot 原生加载）
        self.assertEqual(config.save_config_async.await_count, 1)
        manager.load_provider.assert_not_awaited()
        source = config["provider_sources"][0]
        self.assertEqual(source["id"], "mmx_minimax_code")
        self.assertEqual(source["type"], "minimax_code")
        self.assertIn("OAuth", source["key"][0])
        self.assertNotEqual(source["api_base"], "")
        self.assertEqual(
            source["managed_by"], "astrbot_plugin_mmx_cli_tool"
        )
        self.assertEqual(
            [(p["id"], p["max_context_tokens"]) for p in config["provider"]],
            [
                ("mmx_minimax_code/MiniMax-M3.1-Flash", 512000),
                ("mmx_minimax_code/MiniMax-M3", 512000),
                ("mmx_minimax_code/MiniMax-M4", 400000),
                ("mmx_minimax_code/DeepSeek-Flash", 400000),
            ],
        )
        for entry in config["provider"]:
            self.assertEqual(
                entry["provider_source_id"], "mmx_minimax_code"
            )
        self.assertEqual(plugin._provider_source_warning, "")
        self.assertEqual(plugin._provider_source_state, "managed")
        self.assertNotIn("region", source)

        # 幂等：重复执行不追加、不落盘
        await plugin._ensure_provider_source()
        self.assertEqual(config.save_config_async.await_count, 1)
        self.assertEqual(len(config["provider_sources"]), 1)
        self.assertEqual(len(config["provider"]), 4)


    async def test_only_migrate_managed_legacy_api_base_placeholder(self):
        context, config, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)
        source = config["provider_sources"][0]
        source["api_base"] = "由插件按登录区域自动注入（agent.minimax.cn / agent.minimax.io）"
        await plugin._ensure_provider_source()
        self.assertEqual(source["api_base"], llm_provider.API_BASE_PLACEHOLDER)
        self.assertIn("code.minimax.cn", source["api_base"])
        self.assertEqual(config.save_config_async.await_count, 2)

        source["api_base"] = "https://custom.example"
        await plugin._ensure_provider_source()
        self.assertEqual(source["api_base"], "https://custom.example")
        self.assertEqual(config.save_config_async.await_count, 2)

    async def test_provider_source_save_failure_retries_on_next_sync(self):
        context, config, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        self.addAsyncCleanup(plugin.terminate)

        save = AsyncMock(side_effect=[OSError("disk full"), True])
        object.__setattr__(config, "save_config_async", save)
        with self.assertRaises(OSError):
            await plugin._ensure_provider_source()
        self.assertTrue(plugin._provider_source_save_pending)
        self.assertEqual(len(config["provider"]), 4)

        await plugin._ensure_provider_source()
        self.assertFalse(plugin._provider_source_save_pending)
        self.assertEqual(save.await_count, 2)


    async def test_region_change_does_not_touch_sources_or_reload(self):
        """换区域重新登录后：不改源配置、不落盘、不重载已加载条目。"""
        context, config, manager = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        for entry in config["provider"]:
            await manager.load_provider(entry)
        loaded = dict(manager.inst_map)
        self.assertCountEqual(loaded, [entry["id"] for entry in config["provider"]])
        manager.load_provider.reset_mock()

        plugin._token_store.save(
            OAuthToken(
                access_token="a",
                refresh_token="r",
                expires_at=9e9,
                region="global",
            )
        )
        saved_before = config.save_config_async.await_count
        sources_before = [dict(x) for x in config["provider_sources"]]
        await plugin._ensure_provider_source()
        self.assertEqual(config.save_config_async.await_count, saved_before)
        self.assertEqual(config["provider_sources"], sources_before)
        self.assertNotIn("region", config["provider_sources"][0])
        manager.load_provider.assert_not_awaited()
        self.assertEqual(manager.inst_map, loaded)

    async def test_terminate_clears_module_token_source(self):
        """正常提供商源路径（无运行时实例）terminate 也必须清理模块来源。"""
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)
        self.assertIsNone(plugin._llm_provider)
        self.assertEqual(llm_provider._module_token_getter, plugin._provider_token)
        await plugin.terminate()
        self.assertEqual(llm_provider._module_token_getter(), "")
        self.assertIsNone(llm_provider._module_credentials_getter)

    async def test_terminate_cleanup_failure_warns_but_still_unregisters(self):
        """terminate 的令牌清理与适配器注销互不影响，失败有 warning 不静默。"""
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        with patch.object(
            main,
            "clear_token_source",
            side_effect=RuntimeError("boom-clear"),
        ):
            with self.assertLogs("astrbot", level="DEBUG") as logs:
                await plugin.terminate()
        joined = "\n".join(logs.output)
        self.assertIn("清理模块级令牌来源失败", joined)
        self.assertIn("boom-clear", joined)
        self.assertNotIn(llm_provider.PROVIDER_TYPE, llm_provider.provider_cls_map)
        self.assertFalse(any(m.type == llm_provider.PROVIDER_TYPE for m in llm_provider.provider_registry))

    async def test_occupied_foreign_source_skips_with_warning(self):
        context, config, _ = provider_context()
        foreign = {
            "id": "mmx_minimax_code",
            "api_base": "http://x",
            "type": "openai_chat_completion",
        }
        config["provider_sources"].append(foreign)
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        self.assertIn("已被其他配置占用", plugin._provider_source_warning)
        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(config["provider"], [])
        self.assertIs(config["provider_sources"][0], foreign)
        self.assertEqual(plugin._provider_source_state, "conflict")

    async def test_config_read_failure_resets_state(self):
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        plugin._provider_source_state = "managed"
        plugin._provider_source_warning = "old"

        def boom():
            raise RuntimeError("no config")

        context.get_config = boom
        with self.assertRaisesRegex(RuntimeError, "no config"):
            await self.initialize(plugin)
        self.assertFalse(context.service.probe("piexian/astrbot_plugin_mmx_cli_tool", "minimax"))
        self.assertEqual(plugin._provider_source_state, "")
        self.assertEqual(plugin._provider_source_warning, "")

    async def test_user_managed_same_type_source_is_left_alone(self):
        context, config, manager = provider_context()
        mine = {
            "id": "mmx_minimax_code",
            "type": "minimax_code",
            "api_base": "http://x",
        }
        config["provider_sources"].append(mine)
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        self.assertEqual(plugin._provider_source_warning, "")
        self.assertEqual(plugin._provider_source_state, "user_managed")
        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(config["provider"], [])
        self.assertIsNone(plugin._llm_provider)
        self.assertNotIn("mmx_minimax_code", manager.inst_map)
        self.assertEqual(
            mine,
            {
                "id": "mmx_minimax_code",
                "type": "minimax_code",
                "api_base": "http://x",
            },
        )

    async def test_switch_off_leaves_config_untouched(self):
        import astrbot.core.provider.register as reg

        context, config, manager = provider_context()
        plugin = main.Main(
            context,
            {"api_key": ["k"], "auto_create_provider_source": False},
        )
        plugin._token_store.save(
            OAuthToken("a", "r", 9e9, region="global", login_epoch="e1")
        )
        await self.initialize(plugin)

        self.assertEqual(plugin._provider_source_state, "disabled")
        self.assertEqual(plugin._provider_source_warning, "")
        self.assertEqual(config["provider_sources"], [])
        self.assertEqual(config["provider"], [])
        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(manager.inst_map, {})
        self.assertIsNone(plugin._llm_provider)
        self.assertIn("minimax_code", reg.provider_cls_map)
        self.assertEqual(llm_provider._module_token_getter(), "a")
        self.assertEqual(llm_provider._module_region(), "global")

        # 登录后同步同样不触碰配置、不走回退
        with patch.object(
            plugin, "_ensure_provider_source", AsyncMock()
        ) as ensure:
            await plugin._sync_provider_source()
            ensure.assert_not_awaited()
        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(plugin._provider_source_state, "disabled")

    async def test_switch_off_keeps_existing_managed_source(self):
        context, config, _ = provider_context()
        managed = {
            "id": "mmx_minimax_code",
            "type": "minimax_code",
            "managed_by": "astrbot_plugin_mmx_cli_tool",
            "region": "cn",
        }
        config["provider_sources"].append(managed)
        plugin = main.Main(
            context, {"api_key": ["k"], "auto_create_provider_source": False}
        )
        await self.initialize(plugin)

        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(config["provider"], [])
        self.assertEqual(managed["region"], "cn")
        self.assertEqual(len(config["provider_sources"]), 1)

    async def test_unregister_runtime_provider_keeps_token_source(self):
        context, _, _ = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)
        plugin._token_store.save(
            OAuthToken("a", "r", 9e9, region="global", login_epoch="e1")
        )
        self.assertTrue(await plugin._register_llm_provider())
        await plugin._unregister_llm_provider()
        self.assertEqual(llm_provider._module_token_getter(), "a")
        self.assertEqual(llm_provider._module_region(), "global")


def legacy_module_provider(entry):
    """从同一路径单独载入上一代适配器类，保留当前模块的注册和绑定。"""
    spec = sys.modules["astrbot_plugin_mmx_cli_tool.mmx.llm_provider"].__spec__
    previous = module_from_spec(spec)
    spec.loader.exec_module(previous)
    inst = previous.MiniMaxCodeProvider(dict(entry))
    inst.terminate = AsyncMock(wraps=inst.terminate)
    return inst


class ProviderReloadRecoveryTests(HostCase):
    """插件重载后 MiniMax Code 原生实例的终止与恢复。"""

    def _source(self, source_id="mmx_minimax_code", **extra):
        source = {"id": source_id, "type": "minimax_code", "api_base": "http://x"}
        source.update(extra)
        return source

    def _entry(self, model, source_id="mmx_minimax_code", **extra):
        entry = {
            "id": f"{source_id}/{model}",
            "enable": True,
            "provider_source_id": source_id,
            "model": model,
            "custom_extra_body": {},
        }
        entry.update(extra)
        return entry

    def _place_stale(self, manager, *entries):
        stale = [legacy_module_provider(entry) for entry in entries]
        for inst in stale:
            manager.provider_insts.append(inst)
            manager.inst_map[inst.provider_config["id"]] = inst
        return stale

    def _save_login(self, plugin, token="a"):

        plugin._token_store.save(
            OAuthToken(token, "r", 9e9, region="cn", login_epoch="login-1")
        )

    async def test_switch_off_replaces_stale_instances_for_custom_source(self):
        """开关关闭 + 手动自定义源/模型：旧模块残留被终止并按当前模块恢复，配置不动。"""
        context, config, manager = provider_context()
        source = self._source("my_own_source")
        entry_a = self._entry("MyModel-A", "my_own_source")
        entry_b = self._entry("MyModel-B", "my_own_source")
        config["provider_sources"].append(source)
        config["provider"].extend([entry_a, entry_b])
        stale = self._place_stale(manager, entry_a, entry_b)
        setattr(manager, main._PROVIDER_HOT_FLAG, True)

        plugin = main.Main(
            context,
            {"api_key": ["k"], "auto_create_provider_source": False},
        )
        self._save_login(plugin, "tok-SUPERSECRET")
        await self.initialize(plugin)

        self.assertEqual(plugin._provider_source_state, "disabled")
        for inst in stale:
            inst.terminate.assert_awaited_once()
        self.assertIsNot(manager.inst_map.get(entry_a["id"]), stale[0])
        self.assertIsNot(manager.inst_map.get(entry_b["id"]), stale[1])
        fresh_a = manager.inst_map[entry_a["id"]]
        fresh_b = manager.inst_map[entry_b["id"]]
        self.assertIsInstance(fresh_a, llm_provider.MiniMaxCodeProvider)
        self.assertIsInstance(fresh_b, llm_provider.MiniMaxCodeProvider)
        # 新实例读取新模块令牌来源（登录态令牌），不再是旧模块的空令牌
        self.assertEqual(fresh_a.get_current_key(), "tok-SUPERSECRET")
        self.assertEqual(fresh_b.get_current_key(), "tok-SUPERSECRET")
        # 配置不变、不落盘
        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(config["provider_sources"], [source])
        self.assertEqual(config["provider"], [entry_a, entry_b])

    async def test_reload_recovers_user_managed_source(self):
        """手动创建的同类型默认源：不改配置归属，但旧实例同样被恢复。"""
        context, config, manager = provider_context()
        source = self._source()  # 无 managed_by：用户自管
        entries = [
            self._entry("MiniMax-M3.1-Flash"),
            self._entry("MiniMax-M3"),
        ]
        config["provider_sources"].append(source)
        config["provider"].extend(entries)
        stale = self._place_stale(manager, *entries)
        setattr(manager, main._PROVIDER_HOT_FLAG, True)

        plugin = main.Main(context, {"api_key": ["k"]})
        self._save_login(plugin)
        await self.initialize(plugin)

        self.assertEqual(plugin._provider_source_state, "user_managed")
        self.assertNotIn("managed_by", source)
        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(config["provider_sources"], [source])
        for inst in stale:
            inst.terminate.assert_awaited_once()
        for entry in entries:
            self.assertIsInstance(
                manager.inst_map[entry["id"]],
                llm_provider.MiniMaxCodeProvider,
            )

    async def test_cold_start_leaves_loading_to_astrbot(self):
        """冷启动：ProviderManager 尚未原生加载，插件不抢先加载，无双实例。"""
        context, config, manager = provider_context()
        config["provider_sources"].append(self._source())
        config["provider"].extend(
            [self._entry("MiniMax-M3.1-Flash"), self._entry("MiniMax-M3")]
        )
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        self.assertEqual(manager.provider_insts, [])
        self.assertEqual(manager.inst_map, {})
        self.assertFalse(getattr(manager, main._PROVIDER_HOT_FLAG, False))

    async def test_hot_recovery_loads_missing_and_skips_healthy(self):
        """热环境缺失实例补加载；健康且属于当前模块的实例不被重复加载。"""
        context, config, manager = provider_context()
        source = self._source(managed_by="astrbot_plugin_mmx_cli_tool")
        entry_a = self._entry("MiniMax-M3.1-Flash", max_context_tokens=1000000)
        entry_b = self._entry("MiniMax-M3")
        config["provider_sources"].append(source)
        config["provider"].extend([entry_a, entry_b])
        healthy = llm_provider.MiniMaxCodeProvider(dict(entry_a))
        manager.provider_insts.append(healthy)
        manager.inst_map[entry_a["id"]] = healthy
        stale = self._place_stale(manager, entry_b)
        setattr(manager, main._PROVIDER_HOT_FLAG, True)

        plugin = main.Main(context, {"api_key": ["k"]})
        self._save_login(plugin)
        await self.initialize(plugin)

        stale[0].terminate.assert_awaited_once()
        self.assertIs(manager.inst_map[entry_a["id"]], healthy)
        self.assertIsInstance(
            manager.inst_map[entry_b["id"]],
            llm_provider.MiniMaxCodeProvider,
        )
        added = config["provider"][2:]
        self.assertEqual(
            [(item["model"], item["max_context_tokens"]) for item in added],
            [("MiniMax-M4", 400000), ("DeepSeek-Flash", 400000)],
        )
        for item in added:
            self.assertIn(item["id"], manager.inst_map)
        self.assertEqual(config["provider"][0]["max_context_tokens"], 1000000)
        # 再次恢复（登录/区域同步路径）不产生新实例
        insts_before = list(manager.provider_insts)
        await plugin._recover_provider_instances()
        self.assertEqual(manager.provider_insts, insts_before)

    async def test_missing_instances_reloaded_when_config_clean(self):
        """配置未变但实例缺失（禁用再启用等热重载）时，补加载且不重复落盘。"""
        context, config, manager = provider_context()
        config["provider_sources"].append(
            self._source(managed_by="astrbot_plugin_mmx_cli_tool")
        )
        entries = [
            self._entry("MiniMax-M3.1-Flash"),
            self._entry("MiniMax-M3"),
            self._entry("MiniMax-M4", max_context_tokens=1000000),
            self._entry("DeepSeek-Flash", max_context_tokens=400000),
        ]
        config["provider"].extend(entries)
        setattr(manager, main._PROVIDER_HOT_FLAG, True)

        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)

        self.assertEqual(config.save_config_async.await_count, 0)
        self.assertEqual(config["provider"][2]["max_context_tokens"], 1000000)
        self.assertEqual(
            list(manager.inst_map),
            [entry["id"] for entry in entries],
        )

    async def test_hot_reload_with_only_minimax_models(self):
        """只有 MiniMax 模型、没有其他供应商的热重载也能恢复。"""
        context, config, manager = provider_context()
        plugin = main.Main(context, {"api_key": ["k"]})
        self._save_login(plugin)
        await self.initialize(plugin)  # 冷启动：只写配置
        for entry in list(config["provider"]):
            await manager.load_provider(dict(entry))  # AstrBot 原生加载
        self.assertEqual(len(manager.provider_insts), 4)

        await plugin.terminate()  # 插件重载：清理全部并打标记
        self.assertEqual(manager.provider_insts, [])
        self.assertEqual(manager.inst_map, {})
        self.assertTrue(getattr(manager, main._PROVIDER_HOT_FLAG, False))

        plugin2 = main.Main(context, {"api_key": ["k"]})
        self.unpublish(plugin)
        await self.initialize(plugin2)
        self.assertEqual(len(manager.provider_insts), 4)
        for inst in manager.provider_insts:
            self.assertIsInstance(inst, llm_provider.MiniMaxCodeProvider)

    async def test_terminate_clears_all_and_reload_respects_config_changes(self):
        """terminate 清理全部本类型实例；禁用、改型、已删除条目不被重新加载。"""
        context, config, manager = provider_context()
        config["provider_sources"].append(
            self._source(managed_by="astrbot_plugin_mmx_cli_tool")
        )
        entry_on = self._entry("MiniMax-M3.1-Flash")
        entry_off = self._entry("MiniMax-M3", enable=False)
        entry_changed = self._entry("MiniMax-M3-Lite", "other_src")
        config["provider"].extend([entry_on, entry_off, entry_changed])
        config["provider_sources"].append(
            {"id": "other_src", "type": "openai_chat_completion"}
        )
        # 改型前遗留的旧实例与已删除条目的残留
        legacy_changed = legacy_module_provider(entry_changed)
        legacy_gone = legacy_module_provider(
            self._entry("Gone", "mmx_minimax_code")
        )
        for inst in (legacy_changed, legacy_gone):
            manager.provider_insts.append(inst)
            manager.inst_map[inst.provider_config["id"]] = inst
        foreign = SimpleNamespace(
            provider_config={"id": "other/m", "type": "openai_chat_completion"}
        )
        manager.provider_insts.append(foreign)
        manager.inst_map["other/m"] = foreign

        plugin = main.Main(context, {"api_key": ["k"]})
        self._save_login(plugin)
        await self.initialize(plugin)  # 旧模块残留构成热环境：初始化即恢复原生条目
        self.assertTrue(await plugin._register_llm_provider())

        await plugin.terminate()
        # 全部本类型实例清理：旧模块残留 + 运行时直注册；其他类型不动
        self.assertEqual(
            [inst for inst in manager.provider_insts if inst is not foreign],
            [],
        )
        legacy_changed.terminate.assert_awaited_once()
        legacy_gone.terminate.assert_awaited_once()
        self.assertTrue(getattr(manager, main._PROVIDER_HOT_FLAG, False))

        plugin2 = main.Main(context, {"api_key": ["k"]})
        self.unpublish(plugin)
        await self.initialize(plugin2)
        # 只恢复启用且仍为 minimax_code 的条目
        self.assertEqual(
            [
                pid
                for pid, inst in manager.inst_map.items()
                if inst is not foreign
            ],
            [
                entry_on["id"],
                "mmx_minimax_code/MiniMax-M4",
                "mmx_minimax_code/DeepSeek-Flash",
            ],
        )

    async def test_reload_logs_key_events_without_tokens(self):
        """关键事件有日志（注销/终止/恢复/失败原因/冷启动跳过），且不含令牌。"""
        cold_context, _, _ = provider_context()
        cold_plugin = main.Main(cold_context, {"api_key": ["k"]})
        with self.assertLogs("astrbot", level="DEBUG") as cold_logs:
            await self.initialize(cold_plugin)
        self.assertTrue(
            any("冷启动" in line for line in cold_logs.output)
        )

        context, config, manager = provider_context()
        config["provider_sources"].append(
            self._source(managed_by="astrbot_plugin_mmx_cli_tool")
        )
        config["provider"].extend(
            [
                self._entry("MiniMax-M3.1-Flash"),
                self._entry("MiniMax-M3"),
                self._entry("MiniMax-M3-Lite"),
            ]
        )
        plugin = main.Main(context, {"api_key": ["k"]})
        self._save_login(plugin, "tok-SUPERSECRET")
        with self.assertLogs("astrbot", level="DEBUG"):
            await self.initialize(plugin)  # 冷启动不加载

        original_load = manager.load_provider

        async def failing_load(provider_config):
            pid = provider_config["id"]
            if pid.endswith("MiniMax-M3"):
                raise RuntimeError("boom")
            if pid.endswith("MiniMax-M3-Lite"):
                return  # 模拟 AstrBot 自身吞掉异常
            await original_load(provider_config)

        manager.load_provider = failing_load
        await manager.load_provider(dict(config["provider"][0]))
        with self.assertLogs("astrbot", level="DEBUG") as logs:
            await plugin.terminate()
            plugin2 = main.Main(context, {"api_key": ["k"]})
            self.unpublish(plugin)
            await self.initialize(plugin2)

        joined = "\n".join(logs.output)
        self.assertIn("已注销 MiniMax Code 供应商适配器", joined)
        self.assertIn("已终止 1 个旧 MiniMax Code 供应商实例", joined)
        # 失败时不再误报"恢复完成"，计数按实际成功/待重试拆分
        self.assertNotIn("恢复完成", joined)
        self.assertIn(
            "MiniMax Code 实例恢复结果：成功终止 0 个旧实例，"
            "成功加载 3 个模型，2 项待重试失败",
            joined,
        )
        self.assertIn("下次同步或重载插件可重试", joined)
        self.assertIn("mmx_minimax_code/MiniMax-M3", joined)
        self.assertIn("boom", joined)
        self.assertIn("mmx_minimax_code/MiniMax-M3-Lite", joined)
        self.assertIn("未进入实例表", joined)
        self.assertFalse(
            any("tok-SUPERSECRET" in line for line in logs.output)
        )

    async def test_failed_recovery_keeps_hot_flag_retryable(self):
        """仅 MiniMax 配置：首次加载失败热标记保留，再次恢复成功才清除，且不落盘。"""
        context, config, manager = provider_context()
        config["provider_sources"].append(
            self._source(managed_by="astrbot_plugin_mmx_cli_tool")
        )
        entry = self._entry("MiniMax-M3.1-Flash")
        config["provider"].append(entry)
        setattr(manager, main._PROVIDER_HOT_FLAG, True)
        plugin = main.Main(context, {"auto_create_provider_source": False})
        real_load = manager.load_provider

        async def failing_load(provider_config):
            raise RuntimeError("boom")

        manager.load_provider = failing_load
        await self.initialize(plugin)
        # 加载失败：热标记保留，下次同步或显式恢复可重试
        self.assertTrue(getattr(manager, main._PROVIDER_HOT_FLAG, False))
        self.assertEqual(manager.inst_map, {})

        manager.load_provider = real_load
        saved_before = config.save_config_async.await_count
        await plugin._recover_provider_instances()
        self.assertIn(entry["id"], manager.inst_map)
        self.assertFalse(getattr(manager, main._PROVIDER_HOT_FLAG, False))
        self.assertEqual(config.save_config_async.await_count, saved_before)

    async def test_sweep_counts_termination_failures(self):
        """部分旧实例终止失败：按实际成功/失败计数记录，失败实例保留待下轮清理。"""
        context, _, manager = provider_context()
        entry_ok = self._entry("MiniMax-Ok", "src")
        entry_bad = self._entry("MiniMax-Bad", "src")
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)
        _, bad = self._place_stale(manager, entry_ok, entry_bad)
        with (
            patch.object(bad, "terminate", side_effect=RuntimeError("boom")),
            self.assertLogs("astrbot", level="DEBUG") as logs,
        ):
            await plugin._sweep_native_provider_instances()
        joined = "\n".join(logs.output)
        self.assertIn("已终止 1 个旧 MiniMax Code 供应商实例", joined)
        self.assertIn("1 个终止失败", joined)
        self.assertIn("boom", joined)
        self.assertIn(entry_bad["id"], manager.inst_map)
        await plugin.terminate()
        self.assertNotIn(entry_bad["id"], manager.inst_map)
        self.assertTrue(getattr(manager, main._PROVIDER_HOT_FLAG, False))

    async def test_disabled_source_models_are_not_reloaded(self):
        """来源禁用时其模型不补加载；其他启用来源不受影响，配置不改写。"""
        context, config, manager = provider_context()
        config["provider_sources"].append(self._source(enable=False))
        config["provider_sources"].append(self._source("other_active"))
        disabled_entries = [
            self._entry("MiniMax-M3.1-Flash"),
            self._entry("MiniMax-M3"),
        ]
        active_entry = self._entry("MyModel-A", "other_active")
        config["provider"].extend(disabled_entries + [active_entry])
        setattr(manager, main._PROVIDER_HOT_FLAG, True)

        plugin = main.Main(
            context,
            {"api_key": ["k"], "auto_create_provider_source": False},
        )
        self._save_login(plugin)
        await self.initialize(plugin)

        self.assertEqual(sorted(manager.inst_map), [active_entry["id"]])
        self.assertEqual(config.save_config_async.await_count, 0)

    async def test_terminate_without_instances_marks_hot_and_recovers(self):
        """配置存在但零实例（如上次加载失败）：terminate 也打热标记，重载后恢复。"""
        context, config, manager = provider_context()
        config["provider_sources"].append(
            self._source(managed_by="astrbot_plugin_mmx_cli_tool")
        )
        entries = [
            self._entry("MiniMax-M3.1-Flash"),
            self._entry("MiniMax-M3"),
            self._entry("MiniMax-M4"),
            self._entry("DeepSeek-Flash"),
        ]
        config["provider"].extend(entries)
        plugin = main.Main(context, {"api_key": ["k"]})
        await self.initialize(plugin)  # 冷启动：无实例，不加载
        self.assertEqual(manager.provider_insts, [])

        await plugin.terminate()  # 零实例同样打热标记
        self.assertTrue(getattr(manager, main._PROVIDER_HOT_FLAG, False))

        plugin2 = main.Main(context, {"api_key": ["k"]})
        self.unpublish(plugin)
        await self.initialize(plugin2)
        self.assertEqual(
            sorted(manager.inst_map),
            sorted(entry["id"] for entry in entries),
        )

    async def test_malformed_provider_config_skips_recovery(self):
        """provider 配置非列表：告警并跳过恢复，不抛异常、不写配置。"""
        context, config, manager = provider_context()
        config["provider_sources"] = None
        setattr(manager, main._PROVIDER_HOT_FLAG, True)
        plugin = main.Main(
            context,
            {"api_key": ["k"], "auto_create_provider_source": False},
        )
        with self.assertLogs("astrbot", level="WARNING") as logs:
            await self.initialize(plugin)
        self.assertTrue(
            any(
                "跳过 MiniMax Code 实例恢复" in line for line in logs.output
            )
        )
        self.assertEqual(manager.provider_insts, [])
        self.assertEqual(config.save_config_async.await_count, 0)
