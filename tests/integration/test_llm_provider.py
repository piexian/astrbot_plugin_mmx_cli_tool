"""真实 Anthropic 供应商的会话隔离、认证重试和请求策略。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextvars import ContextVar
from copy import copy
from unittest.mock import AsyncMock, patch

import httpx
from anthropic import APIConnectionError, AuthenticationError

from tests.integration.host import ChatCase, HostCase, llm_provider
from tests.integration.catalog import catalog_transport, public_catalog
from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic


class StableSessionIdTests(HostCase):
    def test_matches_independent_construction(self):
        seed = "astrbot-mmx\0login-1\0conv-1"
        raw = bytearray(hashlib.sha256(seed.encode()).digest()[:16])
        raw[6] = (raw[6] & 0x0F) | 0x40
        raw[8] = (raw[8] & 0x3F) | 0x80
        expected = "mvs_" + raw.hex()
        actual = llm_provider.stable_session_id("login-1", "conv-1")
        self.assertEqual(actual, expected)
        self.assertEqual(
            actual, llm_provider.stable_session_id("login-1", "conv-1")
        )
        self.assertNotEqual(
            actual, llm_provider.stable_session_id("login-1", "conv-2")
        )
        self.assertNotEqual(
            actual, llm_provider.stable_session_id("login-2", "conv-1")
        )
        self.assertRegex(actual, r"^mvs_[0-9a-f]{32}$")


class ProviderCase(HostCase):
    def provider_for(self, *args, **kwargs):
        provider = llm_provider.MiniMaxCodeProvider(*args, **kwargs)
        self.addAsyncCleanup(provider.terminate)
        return provider


class ProviderBehaviorTests(ProviderCase, ChatCase):
    async def asyncSetUp(self):
        self.requests = []
        self.unauthorized = False
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.reply))
        with patch.object(ProviderAnthropic, "_create_http_client", return_value=self.http):
            self.provider = self.provider_for(
                region="cn",
                token_getter=lambda: "tok-1",
                credentials_getter=lambda: ("tok-1", "login-1"),
            )

    async def test_provider_construction_headers_and_meta(self):
        # 构造与区域：固定 api_base、auth_token 走 Bearer、默认模型
        self.assertEqual(
            self.provider.base_url, "https://code.minimax.cn/mavis/api/v1/llm"
        )
        self.assertEqual(self.provider.client.auth_token, "tok-1")
        self.assertEqual(str(self.provider.client.base_url).rstrip("/"), self.provider.base_url)
        self.assertIn(self.provider._rewrite_outgoing_headers, self.http.event_hooks["request"])
        self.assertEqual(self.provider.get_model(), "MiniMax-M3.1-Flash")
        global_provider = self.provider_for(
            region="global", token_getter=lambda: "t"
        )
        self.assertEqual(
            global_provider.base_url, "https://code.minimax.io/mavis/api/v1/llm"
        )

        # 每请求注入 Mavis 头与当前 Bearer
        headers = self.provider.resolve_request_headers(
            conversation_id="conv-meta",
            umo=None,
            request_id="req-1",
            model="MiniMax-M3",
            default_headers=None,
        )
        self.assertEqual(headers["Authorization"], "Bearer tok-1")
        self.assertEqual(headers["User-Agent"], "MiniMaxAgent")
        self.assertEqual(headers["X-Mavis-Agent-Id"], "main")
        self.assertTrue(re.fullmatch(r"-?\d+", headers["X-Mavis-Timezone-Offset"]))
        self.assertEqual(
            headers["X-Mavis-Session-Id"],
            llm_provider.stable_session_id("login-1", "conv-meta"),
        )

        # meta 与密钥
        meta = self.provider.meta()
        self.assertEqual(meta.id, "mmx_minimax_code")
        self.assertEqual(meta.provider_type.value, "chat_completion")
        self.assertEqual(self.provider.get_current_key(), "tok-1")
        self.provider.set_key("other")  # OAuth 令牌不可外部改写
        self.assertEqual(self.provider.get_current_key(), "tok-1")

    @staticmethod
    def _outgoing_request(conversation_id="conv-1", *, stream=False):
        headers = {
            "User-Agent": "astrbot/4.29.0",
            "Authorization": "Bearer stale",
            "X-Api-Key": "stale-key",
            "X-Stainless-Lang": "python",
            "X-Custom-Unknown": "drop",
            "anthropic-beta": "unsupported",
            "Cookie": "drop",
        }
        if conversation_id is not None:
            headers["x-astrbot-conversation-id"] = conversation_id
            headers["x-astrbot-request-id"] = "drop"
        return httpx.Request(
            "POST",
            "https://code.minimax.cn/mavis/api/v1/llm/v1/messages",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}], "stream": stream},
        )

    async def test_same_instance_follows_region_switch(self):
        """同一实例随登录区域切换，下一次请求即改写目标主机，无需重载。"""
        region = {"value": "cn"}
        provider = self.provider_for(
            token_getter=lambda: "tok-1",
            credentials_getter=lambda: ("tok-1", "login-1"),
            region_getter=lambda: region["value"],
        )
        for value, host in (
            ("cn", "code.minimax.cn"),
            ("global", "code.minimax.io"),
            ("", "code.minimax.cn"),  # 未登录：兜底 cn
            ("bogus", "code.minimax.cn"),  # 非法区域：兜底 cn
        ):
            region["value"] = value
            request = self._outgoing_request()
            await provider._rewrite_outgoing_headers(request)
            self.assertEqual(request.url.host, host, value)
            self.assertEqual(request.url.scheme, "https")
            self.assertEqual(request.headers["Host"], host)
            self.assertEqual(request.url.path, "/mavis/api/v1/llm/v1/messages")

    async def test_invalid_fallback_region_normalized(self):
        provider = self.provider_for(
            region="weird",
            token_getter=lambda: "tok-1",
            credentials_getter=lambda: ("tok-1", "login-1"),
            region_getter=lambda: "",
        )
        self.assertEqual(provider._region, "cn")
        request = self._outgoing_request()
        await provider._rewrite_outgoing_headers(request)
        self.assertEqual(request.url.host, "code.minimax.cn")

    async def test_region_rewrite_reaches_transport(self):
        """改写后的目标主机必须真正到达传输层。"""
        captured = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http_client.aclose)
        with patch.object(
            ProviderAnthropic, "_create_http_client", return_value=http_client
        ):
            provider = self.provider_for(
                token_getter=lambda: "tok-1",
                credentials_getter=lambda: ("tok-1", "login-1"),
                region_getter=lambda: "global",
            )
        await http_client.send(self._outgoing_request())
        self.assertEqual(captured[0].url.host, "code.minimax.io")
        self.assertEqual(captured[0].headers["Host"], "code.minimax.io")
        self.assertEqual(captured[0].url.path, "/mavis/api/v1/llm/v1/messages")

    async def test_get_models_uses_login_region(self):
        region = {"value": "global"}
        provider = self.provider_for(
            token_getter=lambda: "tok-1",
            region_getter=lambda: region["value"],
        )
        calls = []

        def handler(request):
            name = request.url.params["region"]
            calls.append((request.url.host, name))
            return httpx.Response(200, json=public_catalog({f"model-{name}": {}}))

        with catalog_transport(llm_provider, handler):
            self.assertEqual(await provider.get_models(), ["model-en"])
            region["value"] = "cn"
            self.assertEqual(await provider.get_models(), ["model-cn"])
            region["value"] = "global"
            self.assertEqual(await provider.get_models(), ["model-en"])
        self.assertEqual(calls, [("code.minimax.io", "en"), ("code.minimax.cn", "cn")])

    async def test_outgoing_headers_are_whitelisted_per_conversation(self):
        captured = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"ok": True}, request=request)

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http_client.aclose)
        with patch.object(
            ProviderAnthropic, "_create_http_client", return_value=http_client
        ):
            provider = self.provider_for(
                region="cn",
                token_getter=lambda: "tok-1",
                credentials_getter=lambda: ("tok-1", "login-1"),
            )
        configured_client = provider.client._client
        self.assertIs(configured_client, http_client)
        for outgoing in (
            self._outgoing_request(),
            self._outgoing_request(),
            self._outgoing_request("conv-2"),
        ):
            await configured_client.send(outgoing)

        self.assertEqual(len(captured), 3)
        request, same, other = captured
        expected_session = llm_provider.stable_session_id("login-1", "conv-1")
        self.assertEqual(request.headers["X-Mavis-Session-Id"], expected_session)
        self.assertEqual(request.headers["Authorization"], "Bearer tok-1")
        self.assertEqual(request.headers["User-Agent"], "MiniMaxAgent")
        self.assertEqual(request.headers["Accept"], "application/json")
        self.assertEqual(request.headers["anthropic-version"], "2023-06-01")
        allowed = {
            "accept-encoding",
            "connection",
            "content-length",
            "host",
            "authorization",
            "user-agent",
            "x-mavis-session-id",
            "x-mavis-agent-id",
            "x-mavis-timezone-offset",
            "anthropic-version",
            "content-type",
            "accept",
        }
        self.assertLessEqual(set(request.headers.keys()), allowed)
        self.assertNotIn("x-astrbot-conversation-id", request.headers)
        self.assertNotIn("x-stainless-lang", request.headers)
        self.assertNotIn("x-custom-unknown", request.headers)
        self.assertEqual(same.headers["X-Mavis-Session-Id"], expected_session)
        self.assertNotEqual(other.headers["X-Mavis-Session-Id"], expected_session)

    async def test_outgoing_stream_without_conversation(self):
        request = self._outgoing_request(None, stream=True)
        await self.provider._rewrite_outgoing_headers(request)
        self.assertEqual(request.headers["Accept"], "text/event-stream")
        self.assertRegex(request.headers["X-Mavis-Session-Id"], r"^mvs_[0-9a-f]{32}$")

    def reply(self, request):
        self.requests.append(request)
        if self.unauthorized:
            self.unauthorized = False
            return httpx.Response(401, json={"error": {"message": "expired"}})
        body = json.loads(request.content)
        message = {
            "type": "message", "role": "assistant", "id": "fixture", "model": body["model"],
            "usage": {"input_tokens": 1, "output_tokens": 1}, "content": [],
        }
        if not body["stream"]:
            message.update(content=[{"type": "text", "text": "ok"}], stop_reason="end_turn")
            return httpx.Response(200, json=message)
        events = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            *({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}
              for text in ("a", "b")),
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)

    async def test_positional_session_id_is_mapped_for_text_and_stream(self):
        response = await self.provider.text_chat("hi", "conv-positional")
        self.assertEqual(response.completion_text, "ok")
        chunks = [c async for c in self.provider.text_chat_stream("hi", "conv-stream-positional")]
        self.assertEqual(chunks[-1].completion_text, "ab")
        self.assertEqual(
            [r.headers["X-Mavis-Session-Id"] for r in self.requests],
            [llm_provider.stable_session_id("login-1", cid) for cid in ("conv-positional", "conv-stream-positional")],
        )

    async def test_no_conversation_requests_are_isolated_and_retry_stable(self):
        self.unauthorized = True
        self.provider._auth_refresher = AsyncMock()
        for _ in range(2):
            response = await self.provider.text_chat(prompt="hi")
            self.assertEqual(response.completion_text, "ok")
        self.provider._auth_refresher.assert_awaited_once()
        first, retry, independent = (r.headers["X-Mavis-Session-Id"] for r in self.requests)
        self.assertEqual(first, retry)
        self.assertNotEqual(first, independent)

    async def test_token_refresh_preserves_conversation_session(self):
        state = {"token": "tok-1"}
        provider = self.provider_for(
            region="cn",
            token_getter=lambda: state["token"],
            credentials_getter=lambda: (state["token"], "login-1"),
        )
        first = self._outgoing_request()
        await provider._rewrite_outgoing_headers(first)
        state["token"] = "tok-2"
        second = self._outgoing_request()
        await provider._rewrite_outgoing_headers(second)
        self.assertEqual(second.headers["Authorization"], "Bearer tok-2")
        self.assertEqual(
            second.headers["X-Mavis-Session-Id"],
            first.headers["X-Mavis-Session-Id"],
        )

    async def test_account_change_blocks_outgoing_request(self):
        from astrbot_plugin_mmx_cli_tool.mmx.errors import MiniMaxError

        async def change_account(request):
            self.provider._credentials_getter = lambda: ("tok-2", "login-2")

        self.http.event_hooks["request"].insert(0, change_account)
        self.provider.client.max_retries = 0
        with self.assertRaises(APIConnectionError) as raised:
            await self.provider.text_chat(prompt="hi", request_max_retries=1)
        self.assertIsInstance(raised.exception.__cause__, MiniMaxError)
        self.assertIn("账号已切换", str(raised.exception.__cause__))
        self.assertEqual(self.requests, [])

    async def test_auth_retry_does_not_cross_login(self):
        async def change_account():
            self.provider._credentials_getter = lambda: ("tok-2", "login-2")

        self.unauthorized = True
        self.provider._auth_refresher = AsyncMock(side_effect=change_account)
        with self.assertRaises(AuthenticationError):
            await self.provider.text_chat(prompt="hi")
        self.assertEqual(len(self.requests), 1)
        self.provider._auth_refresher.assert_awaited_once()

    async def test_outgoing_uses_conversation_kwargs_when_header_absent(self):
        with patch("astrbot.core.provider.sources.anthropic_source.build_conversation_headers", return_value={}):
            response = await self.provider.text_chat(prompt="hi", conversation_id="conv-kwargs")
        self.assertEqual(response.completion_text, "ok")
        self.assertEqual(self.requests[0].headers["X-Mavis-Session-Id"],
                         llm_provider.stable_session_id("login-1", "conv-kwargs"))

    async def test_get_models_uses_account_catalog_order(self):
        order = ["MiniMax-M4", "MiniMax-Internal-Model", "DeepSeek-Flash"]

        def handler(request):
            self.assertEqual(request.headers["Authorization"], "Bearer tok-1")
            self.assertEqual(request.url.path, "/mavis/api/v1/models")
            self.assertEqual(dict(request.url.params), {"region": "cn", "buildEnv": "prod"})
            models = {
                **dict.fromkeys(reversed(order), {}),
                "disabled-model": {"enabled": False},
            }
            return httpx.Response(
                200,
                json=public_catalog(models, order=[*order, "disabled-model"]),
            )

        with catalog_transport(llm_provider, handler):
            self.assertEqual(await self.provider.get_models(), order)

    async def test_catalog_retries_without_credentials_only_on_auth_rejection(self):
        calls = []
        token = "expired"
        provider = self.provider_for(token_getter=lambda: token)

        def handler(request):
            auth = request.headers.get("Authorization")
            calls.append(auth)
            if auth == "Bearer expired":
                return httpx.Response(401)
            if auth == "Bearer denied":
                return httpx.Response(403)
            name = "account-model" if auth else "public-model"
            return httpx.Response(200, json=public_catalog({name: {}}))

        with catalog_transport(llm_provider, handler):
            self.assertEqual(await provider.get_models(), ["public-model"])
            token = "denied"
            self.assertEqual(await provider.get_models(), ["public-model"])
            token = "renewed"
            self.assertEqual(await provider.get_models(), ["account-model"])
            self.assertEqual(await provider.get_models(), ["account-model"])
            token = ""
            self.assertEqual(await provider.get_models(), ["public-model"])
        self.assertEqual(calls, [
            "Bearer expired", None, "Bearer denied", None, "Bearer renewed", None,
        ])

    async def test_catalog_rejects_result_if_account_changed_during_request(self):
        login = ("token-a", "login-a")
        provider = self.provider_for(credentials_getter=lambda: login)

        def handler(request):
            nonlocal login
            if request.headers["Authorization"] == "Bearer token-a":
                login = ("token-b", "login-b")
                return httpx.Response(200, json=public_catalog({"model-a": {}}))
            return httpx.Response(200, json=public_catalog({"model-b": {}}))

        with catalog_transport(llm_provider, handler):
            with self.assertRaisesRegex(llm_provider.MiniMaxError, "账号已切换"):
                await provider.get_models()
            self.assertEqual(await provider.get_models(), ["model-b"])

    async def test_get_models_keeps_empty_catalog_when_all_models_disabled(self):
        def handler(request):
            return httpx.Response(
                200,
                json=public_catalog(
                    {
                        "MiniMax-M4": {"enabled": False},
                        "DeepSeek-Flash": {"enabled": False},
                    }
                ),
            )

        with catalog_transport(llm_provider, handler):
            self.assertEqual(await self.provider.get_models(), [])

    async def test_get_models_offline_lists_m4_and_deepseek_without_changing_default(self):
        def offline(request):
            raise httpx.ConnectError("offline", request=request)

        with catalog_transport(llm_provider, offline):
            self.assertEqual(
                await self.provider.get_models(),
                ["MiniMax-M3.1-Flash", "MiniMax-M3", "MiniMax-M4", "DeepSeek-Flash"],
            )
        self.assertEqual(self.provider.get_model(), "MiniMax-M3.1-Flash")

    async def test_text_chat_stream_retries_before_first_chunk(self):
        self.unauthorized = True
        self.provider._auth_refresher = AsyncMock()
        chunks = [c async for c in self.provider.text_chat_stream(prompt="hi")]
        self.assertEqual([c.completion_text for c in chunks if c.is_chunk and c.completion_text], ["a", "b"])
        self.assertEqual(len(self.requests), 2)
        self.provider._auth_refresher.assert_awaited_once()

    async def test_concurrent_requests_keep_own_effort(self):
        ready = asyncio.Barrier(2)
        level = ContextVar("effort")
        self.provider._effort_getter = level.get

        async def send(session, effort):
            level.set(effort)
            await self.provider.text_chat("hi", session)

        async def hold_until_both_arrive(request):
            await ready.wait()

        self.http.event_hooks["request"].append(hold_until_both_arrive)
        async with asyncio.timeout(5):
            await asyncio.gather(send("first", "low"), send("second", "high"))
        self.assertCountEqual(
            [
                (r.headers["X-Mavis-Session-Id"], json.loads(r.content)["output_config"]["effort"])
                for r in self.requests
            ],
            [
                (llm_provider.stable_session_id("login-1", cid), effort)
                for cid, effort in (("first", "low"), ("second", "high"))
            ],
        )


class PayloadPreparationTests(ProviderCase):
    """按请求选择模型并验证目录、宿主 thinking 与独立配置。"""

    async def asyncSetUp(self):
        self.effort_holder = {"value": "default"}
        self.region = "cn"
        self.catalog_requests = []
        self.catalog_reply = lambda request: httpx.Response(503)

        def handler(request):
            self.catalog_requests.append(request)
            return self.catalog_reply(request)

        self.enterContext(catalog_transport(llm_provider, handler))
        llm_provider.set_token_source(
            lambda: "tok-1",
            effort_getter=lambda: self.effort_holder["value"],
            region_getter=lambda: self.region,
        )
        self.provider = self.provider_for(
            region="cn",
            token_getter=lambda: "tok-1",
            credentials_getter=lambda: ("tok-1", "login-1"),
        )

    def _config_provider(self, provider_config):
        return self.provider_for(
            region="cn",
            provider_config=provider_config,
            token_getter=lambda: "tok-1",
            credentials_getter=lambda: ("tok-1", "login-1"),
        )

    async def _prepared(self, provider=None, *, payloads=None):
        provider = provider or self.provider
        if payloads is None:
            payloads = {"model": provider.get_model()}
        selected = await provider._provider_for_request(payloads)
        selected._apply_thinking_config(payloads)
        return {**payloads, **selected.provider_config["custom_extra_body"]}

    async def test_first_m4_uses_catalog_options_and_refreshes_after_ttl(self):
        default = "medium"
        options = ["default", "medium", "catalog-only"]
        self.catalog_reply = lambda request: httpx.Response(200, json=public_catalog({
            "MiniMax-M4": {"effort_options": options, "default_effort": default},
            "online-only": {},
        }, ttl=7))
        provider = self._config_provider({
            "model": "MiniMax-M4",
            "custom_extra_body": {"output_config": {"effort": "default"}, "reasoning_effort": "medium"},
        })
        clock = self.enterContext(patch.object(llm_provider.model_catalog, "monotonic", return_value=100))
        final = await self._prepared(provider)
        self.assertEqual(final["output_config"], {"effort": "medium"})
        self.assertEqual(await self.provider.get_models(), ["MiniMax-M4", "online-only"])

        for selected, expected in (("catalog-only", "catalog-only"), ("high", "medium")):
            final = await self._prepared(payloads={
                "model": "MiniMax-M4", "output_config": {"effort": selected},
            })
            self.assertEqual(final["output_config"], {"effort": expected})
        default = "catalog-only"
        clock.return_value = 106
        final = await self._prepared(provider)
        self.assertEqual(final["output_config"], {"effort": "medium"})
        self.assertEqual(len(self.catalog_requests), 1)
        clock.return_value = 107
        final = await self._prepared(provider)
        self.assertEqual(final["output_config"], {"effort": "catalog-only"})
        self.assertEqual(len(self.catalog_requests), 2)

    async def test_global_list_primes_policy_for_another_provider(self):
        self.region = "global"
        self.catalog_reply = lambda request: httpx.Response(200, json=public_catalog({
            "MiniMax-M4": {"effort_options": ["low", "high"], "default_effort": "low"},
        }))
        self.assertEqual(await self.provider.get_models(), ["MiniMax-M4"])
        provider = self._config_provider({"model": "MiniMax-M4"})
        final = await self._prepared(provider)
        self.assertEqual(final["output_config"], {"effort": "low"})
        self.assertEqual([r.url.params["region"] for r in self.catalog_requests], ["en"])

    async def test_global_catalog_can_recommend_literal_default(self):
        self.region = "global"
        m4 = {"effort_options": ["default", "catalog-only", "low"], "default_effort": "default"}
        self.catalog_reply = lambda _: httpx.Response(200, json=public_catalog({"MiniMax-M4": m4}))
        provider = self._config_provider({"model": "MiniMax-M4"})
        for selected in ("default", "catalog-only"):
            self.effort_holder["value"] = selected
            with self.subTest(selected=selected):
                final = await self._prepared(provider)
                self.assertEqual(final["output_config"], {"effort": selected})

    async def test_catalog_uses_middle_option_for_missing_or_invalid_default(self):
        provider = self._config_provider({"model": "MiniMax-M4"})
        for region, options, fields, expected in (
            ("cn", ["high", "catalog-middle", "low"], {}, "catalog-middle"),
            ("global", ["max", "low", "medium", "high"], {"default_effort": "unlisted"}, "medium"),
        ):
            self.region = region
            catalog = public_catalog({"MiniMax-M4": {"effort_options": options, **fields}})
            self.catalog_reply = lambda _, body=catalog: httpx.Response(200, json=body)
            with self.subTest(region=region):
                final = await self._prepared(provider)
                self.assertEqual(final["output_config"], {"effort": expected})

    async def test_concurrent_offline_requests_share_snapshot_until_retry(self):
        async def outage(request):
            await asyncio.sleep(0)
            return httpx.Response(503)

        self.catalog_reply = outage
        self.region = "global"
        clock = self.enterContext(
            patch.object(llm_provider.model_catalog, "monotonic", return_value=0)
        )
        provider = self._config_provider({"model": "MiniMax-M4"})
        first, listing = await asyncio.gather(
            self._prepared(provider), self.provider.get_models()
        )
        self.assertEqual(first["output_config"], {"effort": "max"})
        self.assertIn("MiniMax-M4", listing)
        self.catalog_reply = lambda request: httpx.Response(200, json=public_catalog({
            "MiniMax-M4": {"effort_options": ["low"], "default_effort": "low"},
        }))
        clock.return_value = 299
        before = await self._prepared(provider)
        self.assertEqual(before["output_config"], {"effort": "max"})
        self.assertEqual(len(self.catalog_requests), 1)
        clock.return_value = 300
        after = await self._prepared(provider)
        self.assertEqual(after["output_config"], {"effort": "low"})
        self.assertEqual(len(self.catalog_requests), 2)

    async def test_non_m4_chat_never_fetches_catalog(self):
        provider = self._config_provider({"model": "MiniMax-M4"})
        for model in ("MiniMax-M3", "MiniMax-M3.1-Flash", "custom"):
            await self._prepared(provider, payloads={"model": model})
        self.assertEqual(self.catalog_requests, [])

    async def test_m4_workbench_effort_tracks_login_region(self):
        provider = self._config_provider({
            "model": "MiniMax-M4",
            "anth_thinking_config": {"budget": 2048},
            "custom_extra_body": {"thinking": {"type": "disabled"}},
        })
        for region in ("cn", "global", "cn"):
            self.region = region
            recommended = "default" if region == "cn" else "max"
            for level in ("default", "low", "medium", "high", "xhigh", "max", "invalid"):
                self.effort_holder["value"] = level
                expected = recommended if level in ("default", "invalid") else level
                with self.subTest(region=self.region, level=level):
                    final = await self._prepared(provider)
                    self.assertNotIn("thinking", final)
                    self.assertEqual(final["output_config"], {"effort": expected})
        self.assertEqual([r.url.params["region"] for r in self.catalog_requests], ["cn", "en"])

    async def test_m4_prefers_valid_explicit_effort_and_keeps_output_fields(self):
        self.region = "global"
        self.effort_holder["value"] = "low"
        for configured, request, native, alias, expected in (
            (" HIGH ", "medium", "low", "max", "high"),
            ("invalid", "medium", "low", "max", "medium"),
            (None, None, "xhigh", "medium", "xhigh"),
            (None, None, None, "medium", "medium"),
            ("default", None, "invalid", None, "max"),
        ):
            provider = self._config_provider({
                "model": "MiniMax-M4",
                "anth_thinking_config": {"type": "adaptive", "effort": native},
                "custom_extra_body": {
                    "output_config": {"effort": configured, "format": {"type": "json_schema"}},
                    "thinking": {"type": "disabled"}, "reasoning_effort": alias,
                    "temperature": 0.7,
                },
            })
            with self.subTest(expected=expected):
                final = await self._prepared(provider, payloads={
                    "model": "MiniMax-M4", "thinking": {"type": "adaptive"},
                    "output_config": {"effort": request, "keep": 1},
                })
                self.assertEqual(final["output_config"], {
                    "effort": expected, "format": {"type": "json_schema"}, "keep": 1,
                })
                self.assertNotIn("thinking", final)
                self.assertNotIn("reasoning_effort", final)
                self.assertEqual(final["temperature"], 0.7)

    async def test_deepseek_flash_uses_own_catalog_policy_and_offline_default(self):
        self.catalog_reply = lambda request: httpx.Response(
            200,
            json=public_catalog(
                {
                    "MiniMax-M4": {
                        "effort_options": ["low", "max"],
                        "default_effort": "max",
                    },
                    "DeepSeek-Flash": {
                        "effort_options": ["low", "high", "default"],
                        "default_effort": "default",
                    },
                }
            ),
        )
        provider = self._config_provider(
            {
                "model": "DeepSeek-Flash",
                "anth_thinking_config": {"budget": 2048},
                "custom_extra_body": {
                    "thinking": {"type": "disabled"},
                    "output_config": {"format": {"type": "json_schema"}},
                },
            }
        )
        for region in ("cn", "global"):
            self.region = region
            for level, expected in (
                ("default", "default"),
                ("high", "high"),
                ("medium", "default"),  # 不在目录选项中时回退 default_effort
            ):
                self.effort_holder["value"] = level
                with self.subTest(region=region, level=level):
                    final = await self._prepared(provider)
                    self.assertNotIn("thinking", final)
                    self.assertEqual(
                        final["output_config"],
                        {"format": {"type": "json_schema"}, "effort": expected},
                    )

        # 离线快照：DeepSeek-Flash 国内与国际站默认均为 default，M4 国际站为 max。
        llm_provider._catalog_cache._entries.clear()
        self.catalog_reply = lambda _: httpx.Response(503)
        self.region = "global"
        self.effort_holder["value"] = "default"
        ds_final = await self._prepared(provider)
        m4_final = await self._prepared(
            provider, payloads={"model": "MiniMax-M4"}
        )
        self.assertEqual(
            ds_final["output_config"],
            {"format": {"type": "json_schema"}, "effort": "default"},
        )
        self.assertEqual(
            m4_final["output_config"],
            {"format": {"type": "json_schema"}, "effort": "max"},
        )

    async def test_request_model_selects_policy_without_changing_provider(self):
        self.region = "global"
        extra = {"thinking": {"type": "disabled"}, "reasoning_effort": "high"}
        expected = {
            "MiniMax-M4": {"output_config": {"effort": "high"}},
            "DeepSeek-Flash": {"output_config": {"effort": "high"}},
            "MiniMax-M3": {"thinking": {"type": "disabled"}},
            "MiniMax-M4-Preview": extra,
            "MiniMax-M3.1-Flash": {
                "thinking": {"type": "disabled"}, "output_config": {"effort": "high"},
            },
        }
        provider = self._config_provider({"model": "MiniMax-M3", "custom_extra_body": extra})
        for model, fields in expected.items():
            with self.subTest(model=model):
                final = await self._prepared(provider, payloads={"model": model})
                self.assertEqual(final, {"model": model, **fields})
                self.assertEqual(provider.get_model(), "MiniMax-M3")

    async def test_extra_body_model_selects_final_policy(self):
        for model, fields in (
            ("MiniMax-M4", {"output_config": {"effort": "default"}}),
            ("DeepSeek-Flash", {"output_config": {"effort": "default"}}),
            ("custom", {"thinking": {"type": "disabled"}}),
        ):
            extra = {"model": model, "thinking": {"type": "disabled"}}
            provider = self._config_provider({"model": "MiniMax-M3", "custom_extra_body": extra})
            final = await self._prepared(
                provider, payloads={"model": "MiniMax-M3.1-Flash"}
            )
            self.assertEqual(final, {"model": model, **fields})

    async def test_generic_payload_fields_are_untouched(self):
        payloads = {
            "messages": [{"role": "user", "content": "hi"}],
            "model": "MiniMax-M3.1-Flash",
            "max_tokens": 1024,
            "metadata": {"user": "u1"},
            "temperature": 0.3,
        }
        original = dict(payloads)
        with patch.object(ProviderAnthropic, "_query", new_callable=AsyncMock) as query:
            tools = object()
            await self.provider._query(payloads, tools)
            self.assertIs(query.await_args.args[-1], tools)
        self.assertEqual(await self._prepared(payloads=payloads), {
            **original, "output_config": {"effort": "default"},
        })

    async def test_anth_thinking_config_restores_explicit_fields(self):
        native = self._config_provider({"anth_thinking_config": {"type": "adaptive", "effort": "high"}})
        result = await self._prepared(native)
        self.assertEqual(result["thinking"], {"type": "adaptive"})
        self.assertEqual(result["output_config"], {"effort": "high"})
        self.effort_holder["value"] = "max"  # 工作台档位在 native 分支不参与
        provider = self._config_provider(
            {
                "id": "native-mix",
                "anth_thinking_config": {"type": "adaptive", "effort": "high"},
                "custom_extra_body": {
                    "output_config": {"effort": "xhigh", "keep": 1},
                    "thinking": {"type": "disabled"},
                },
            }
        )
        final = await self._prepared(provider)
        self.assertEqual(final["thinking"], {"type": "adaptive"})
        self.assertEqual(final["output_config"], {"keep": 1, "effort": "high"})

        # native 未定义 effort：显式档位（非冲突）保留，工作台仍不参与
        provider2 = self._config_provider(
            {
                "id": "native-no-effort",
                "anth_thinking_config": {"type": "adaptive"},
                "custom_extra_body": {"output_config": {"effort": "low"}},
            }
        )
        final2 = await self._prepared(provider2)
        self.assertEqual(final2["thinking"], {"type": "adaptive"})
        self.assertEqual(final2["output_config"], {"effort": "low"})


class AdapterRegistrationTests(ProviderCase):
    def test_register_idempotent_and_unregister(self):
        initial = llm_provider.provider_registry.copy()
        llm_provider.register_provider_adapter_type()
        meta = llm_provider.provider_cls_map["minimax_code"]
        self.assertIs(meta.cls_type, llm_provider.MiniMaxCodeProvider)
        tmpl = meta.default_config_tmpl
        self.assertNotIn("region", tmpl)
        self.assertEqual(tmpl["id"], "mmx_minimax_code")
        self.assertEqual(tmpl["type"], "minimax_code")
        self.assertEqual(tmpl["provider_type"], "chat_completion")
        llm_provider.register_provider_adapter_type()
        self.assertEqual(llm_provider.provider_registry, [*initial, meta])
        llm_provider.unregister_provider_adapter_type()
        self.assertNotIn("minimax_code", llm_provider.provider_cls_map)
        self.assertEqual(llm_provider.provider_registry, initial)

    def test_unregister_compares_metadata_by_identity(self):
        llm_provider.register_provider_adapter_type()
        original = llm_provider.provider_cls_map[llm_provider.PROVIDER_TYPE]
        replacement = copy(original)
        llm_provider.provider_registry.append(replacement)
        llm_provider.provider_cls_map[llm_provider.PROVIDER_TYPE] = replacement
        llm_provider.unregister_provider_adapter_type()
        self.assertIs(llm_provider.provider_cls_map[llm_provider.PROVIDER_TYPE], replacement)
        retained, = [m for m in llm_provider.provider_registry if m.type == llm_provider.PROVIDER_TYPE]
        self.assertIs(retained, replacement)

    async def test_config_mode_construction(self):
        llm_provider.set_token_source(
            lambda: "cfg-tok", credentials_getter=lambda: ("cfg-tok", "cfg-login"), region_getter=lambda: "global",
        )
        provider = self.provider_for({"id": "my_mmcode", "model": "MiniMax-M3.1-Flash", "region": "cn", "timeout": 60})
        self.assertEqual(provider.meta().id, "my_mmcode")
        request = httpx.Request("POST", "https://code.minimax.cn/mavis/api/v1/llm/v1/messages", json={"messages": []})
        await provider._rewrite_outgoing_headers(request)
        self.assertEqual(request.url.host, "code.minimax.io")
        self.assertEqual(request.headers["Host"], "code.minimax.io")
        self.assertEqual(request.url.path, "/mavis/api/v1/llm/v1/messages")
        self.assertEqual(provider.get_current_key(), "cfg-tok")
        self.assertEqual(provider.resolve_request_headers()["Authorization"], "Bearer cfg-tok")
        llm_provider.clear_token_source()
        self.assertEqual(provider.get_current_key(), "")
        self.assertIsNone(llm_provider._module_region_getter)
