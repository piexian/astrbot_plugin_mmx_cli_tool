"""使用真实 AstrBot 和 Anthropic SDK，在本地传输层检查请求体。"""

import json
from unittest.mock import patch

import httpx
from anthropic import BadRequestError

from tests.integration.catalog import catalog_transport, public_catalog
from tests.integration.host import ChatCase, llm_provider


class NativePayloadTests(ChatCase):
    async def test_per_call_model_and_region_on_wire(self):
        catalog_regions = []

        def catalog_reply(request):
            region = request.url.params["region"]
            catalog_regions.append(region)
            m4 = {"effort_options": ["low", "medium", "high"],
                  "default_effort": {"cn": "medium", "en": "low"}[region]}
            ds = {"effort_options": ["low", "high", "default"],
                  "default_effort": "default"}
            return httpx.Response(
                200,
                json=public_catalog({"MiniMax-M4": m4, "DeepSeek-Flash": ds}),
            )

        self.enterContext(catalog_transport(llm_provider, catalog_reply))
        requests = []

        def capture(request):
            requests.append((request.url, json.loads(request.content)))
            return httpx.Response(400, json={"error": {"message": "local capture"}})

        client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(capture))
        )
        output_format = {"type": "json_schema", "schema": {"type": "object"}}
        extra = {"thinking": {"type": "disabled"}, "output_config": {"format": output_format}}
        region = "cn"
        level = "default"
        provider_type = llm_provider.MiniMaxCodeProvider
        with patch.object(provider_type, "_create_http_client", return_value=client):
            provider = provider_type(
                {
                    "model": "MiniMax-M3",
                    "anth_thinking_config": {"budget": 1024},
                    "custom_extra_body": extra,
                },
                region_getter=lambda: region,
                effort_getter=lambda: level,
                token_getter=lambda: "local-test-token",
            )

        self.addAsyncCleanup(provider.terminate)

        def with_effort(effort):
            return {"output_config": {"format": output_format, "effort": effort}}

        for region, model, level, expected in (
            ("cn", "MiniMax-M4", "default", with_effort("medium")),
            ("cn", "DeepSeek-Flash", "default", with_effort("default")),
            ("global", "MiniMax-M4", "default", with_effort("low")),
            ("global", "MiniMax-M4", "high", with_effort("high")),
            ("global", "DeepSeek-Flash", "high", with_effort("high")),
            ("global", "MiniMax-M3", "default", {
                "thinking": {"type": "enabled", "budget_tokens": 1024},
            }),
            ("cn", "custom", "default", extra),
        ):
            for stream in (False, True):
                with self.subTest(region=region, model=model, level=level, stream=stream):
                    with self.assertRaises(BadRequestError):
                        if stream:
                            async for _ in provider.text_chat_stream(prompt="hi", model=model):
                                self.fail("本地传输层不会返回流式消息")
                        else:
                            await provider.text_chat(prompt="hi", model=model)
                    self.assertEqual(len(requests), 1)
                    url, body = requests.pop()
                    host = "agent.minimax.cn" if region == "cn" else "agent.minimax.io"
                    self.assertEqual(url.host, host)
                    self.assertEqual(url.path, "/mavis/api/v1/llm/v1/messages")
                    self.assertEqual((body["model"], body["stream"]), (model, stream))
                    policy_fields = ("thinking", "output_config", "reasoning_effort")
                    self.assertEqual({k: body[k] for k in policy_fields if k in body}, expected)
        self.assertEqual(catalog_regions, ["cn", "en"])
