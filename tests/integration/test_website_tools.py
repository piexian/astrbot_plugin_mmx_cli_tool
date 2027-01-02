"""用真实宿主注册的网站工具验证账号隔离、参数和网关请求。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from tests.integration.host import HostCase, event, main, new_context
from astrbot_plugin_mmx_cli_tool.mmx.oauth import OAuthToken


SITE = {
    "node_id": "site-1",
    "display_name": "示例站点",
    "domain_limit": 3,
    "domains": [
        {"domain": "new.site.example", "url": "https://new.site.example"},
        {"domain": "old.site.example", "url": "https://old.site.example"},
    ],
}


class WebsiteToolTests(HostCase):
    async def asyncSetUp(self):
        context = new_context()
        self.plugin = main.Main(context, {"api_key": ["static-key"]})
        self.addAsyncCleanup(self.plugin.terminate)
        self.tools = {t.name: t for t in context.provider_manager.llm_tools.func_list}
        self.event = event()
        self.event.role = "admin"
        self.context = SimpleNamespace(context=SimpleNamespace(event=self.event))
        self.plugin._token_store.save(OAuthToken("access", "refresh", 9e9, login_epoch="a"))
        self.requests = []
        self.responses = []
        await self.plugin._client._client.aclose()
        self.plugin._client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.respond)
        )

    def respond(self, request):
        self.requests.append(request)
        return self.responses.pop(0)

    async def call(self, tool, **kwargs):
        result = await self.tools[f"mmx_website_{tool}"].call(self.context, **kwargs)
        return json.loads(result)

    def assert_request(self, path, body, *, region="cn", token="access"):
        request = self.requests[-1]
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            str(request.url),
            f"https://code.minimax.{region}/mavis/api/v1/drive/websites/{path}",
        )
        self.assertEqual(request.headers["Authorization"], f"Bearer {token}")
        self.assertEqual(json.loads(request.content), body)

    async def test_admin_and_oauth_are_both_required_even_with_a_static_key(self):
        for role in ("member", "admin"):
            self.event.role = role
            if role == "admin":
                self.plugin._token_store.clear()
            for name, args in (
                ("read", {}),
                ("domain", {"action": "set", "nodeId": "site-1", "subdomain": "new"}),
                ("rename", {"nodeId": "site-1", "displayName": "我的网站"}),
            ):
                with self.subTest(role=role, tool=name):
                    result = await self.call(name, **args)
                    self.assertFalse(result["ok"])
                    self.assertIn("管理员" if role == "member" else "/mmx login", str(result))
        self.assertEqual(self.requests, [])

    async def test_list_ignores_only_invalid_options_and_marks_primary(self):
        self.responses.append(httpx.Response(200, json={
            "websites": [SITE], "total": 5, "has_more": True,
        }))
        result = await self.call(
            "read", offset=2, limit=True, sortBy="deployed_at", sortOrder="sideways",
            nodeId=[], extra="unused",
        )
        self.assertTrue(result["ok"])
        self.assert_request("list", {
            "offset": 2, "limit": 100, "sort_by": "deployed_at", "sort_order": "desc",
        })
        for key in ("limit", "sortOrder", "nodeId", "extra"):
            self.assertIn(key, " ".join(result["warnings"]))
        data = result["data"]
        self.assertEqual(data["total"], 5)
        self.assertTrue(data["has_more"])
        domains = data["websites"][0]["domains"]
        self.assertEqual([d["is_primary"] for d in domains], [True, False])

    async def test_empty_list_and_site_detail_use_distinct_requests(self):
        self.responses.extend([
            httpx.Response(200, json={"total": 0, "has_more": False}),
            httpx.Response(200, json={"state": SITE}),
        ])
        result = await self.call("read", offset=-1, limit=10, sortOrder="asc")
        self.assertEqual(result["data"]["websites"], [])
        self.assertIn("offset", " ".join(result["warnings"]))
        self.assert_request("list", {
            "offset": 0, "limit": 10, "sort_by": "updated_at", "sort_order": "asc",
        })
        result = await self.call("read", nodeId="site-1", limit=10)
        self.assert_request("state/get", {"node_id": "site-1"})
        self.assertIn("limit", " ".join(result["warnings"]))
        self.assertEqual(result["data"]["state"]["domain_limit"], 3)

    async def test_check_alias_with_and_without_site_and_plan(self):
        self.responses.extend([
            httpx.Response(200, json={"code": 0, "availability": 0}),
            httpx.Response(200, json={"code": 0, "availability": 1}),
            httpx.Response(200, json={"code": 9}),
        ])
        result = await self.call("domain", action="check", subdomain=" My-Site ", nodeId=42)
        self.assert_request("alias/check", {"node_id": "", "alias": "my-site"})
        self.assertIn("nodeId", " ".join(result["warnings"]))
        self.assertEqual(result["data"]["availability"], "AVAILABLE")
        result = await self.call("domain", action="check", subdomain="new", nodeId="site-1")
        self.assert_request("alias/check", {"node_id": "site-1", "alias": "new"})
        self.assertEqual(result["data"]["availability"], "BOUND_TO_CURRENT_SITE")
        result = await self.call("domain", action="check", subdomain="new")
        self.assertFalse(result["data"]["custom_domain_supported"])

    async def test_set_unbind_and_rename_send_only_their_own_fields(self):
        self.plugin._token_store.save(
            OAuthToken("access", "refresh", 9e9, region="global", login_epoch="b")
        )
        for action, label in (("set", "new"), ("unbind", "old")):
            self.responses.append(httpx.Response(200, json={"state": SITE}))
            result = await self.call("domain", action=action, nodeId="site-1", subdomain=label)
            self.assertTrue(result["ok"])
            self.assert_request(f"alias/{action}", {"node_id": "site-1", "alias": label}, region="io")
        self.responses.append(httpx.Response(200, json={"state": SITE}))
        result = await self.call("rename", nodeId="site-1", displayName=" 示例站点 ", extra=True)
        self.assertTrue(result["ok"])
        self.assertIn("extra", " ".join(result["warnings"]))
        self.assert_request("name/update", {"node_id": "site-1", "display_name": "示例站点"}, region="io")

    async def test_invalid_required_arguments_never_reach_gateway(self):
        for name, args in (
            ("domain", {"action": "set", "subdomain": "new"}),
            ("domain", {"action": "unbind", "subdomain": "old", "nodeId": 123}),
            ("domain", {"action": "delete", "subdomain": "old", "nodeId": "site-1"}),
            ("domain", {"action": "check", "subdomain": "https://example.com"}),
            ("rename", {"nodeId": "site-1", "displayName": "  "}),
        ):
            with self.subTest(tool=name, args=args):
                result = await self.call(name, **args)
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"])
        self.assertEqual(self.requests, [])

    async def test_rejected_domain_changes_do_not_report_success_or_retry(self):
        for action, code in (("unbind", 17), ("set", 20)):
            self.responses.append(httpx.Response(200, json={"code": code, "state": SITE}))
            result = await self.call("domain", action=action, nodeId="site-1", subdomain="new")
            self.assertFalse(result["ok"])
            self.assertTrue(result["error"])
        self.assertEqual(len(self.requests), 2)

    async def test_401_refresh_replays_the_same_request_once(self):
        self.plugin._oauth.refresh = AsyncMock(
            return_value=OAuthToken("renewed", "refresh-2", 9e9, login_epoch="a")
        )
        self.responses.extend([
            httpx.Response(401),
            httpx.Response(200, json={"state": SITE}),
        ])
        result = await self.call("read", nodeId="site-1")
        self.assertTrue(result["ok"])
        self.plugin._oauth.refresh.assert_awaited_once()
        first, second = self.requests
        self.assertEqual(first.headers["Authorization"], "Bearer access")
        self.assertEqual(first.content, second.content)
        self.assert_request("state/get", {"node_id": "site-1"}, token="renewed")
