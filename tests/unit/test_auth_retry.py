"""覆盖认证重试策略及三种 REST 调用的实际 HTTP 请求。"""

import json
from unittest.mock import AsyncMock, call

import httpx

from tests.offline import OfflineAsyncTestCase
from astrbot_plugin_mmx_cli_tool.mmx.account import MiniMaxCodeAccount
from astrbot_plugin_mmx_cli_tool.mmx.auth_retry import LOGIN_HINT, run_with_auth_retry
from astrbot_plugin_mmx_cli_tool.mmx.client import MiniMaxClient
from astrbot_plugin_mmx_cli_tool.mmx.errors import ErrorCategory, MiniMaxError
from astrbot_plugin_mmx_cli_tool.mmx.matrix import MatrixAPI


class AuthRetryTests(OfflineAsyncTestCase):
    async def test_retry_policy(self):
        auth = MiniMaxError(ErrorCategory.AUTH, "expired")
        quota = MiniMaxError(ErrorCategory.QUOTA, "quota")
        for responses, credentials, expected in (
            ([1], ("global", "new"), 1),
            ([quota], ("global", "new"), quota),
            ([auth], None, auth),
            ([auth, 2], ("global", "new"), 2),
            ([auth], ("cn", ""), None),
            ([auth, auth], ("global", "new"), auth),
            ([auth, quota], ("global", "new"), quota),
        ):
            with self.subTest(responses=responses, credentials=credentials):
                send = AsyncMock(side_effect=responses)
                refresh = AsyncMock(return_value=credentials) if credentials else None
                result = run_with_auth_retry("cn", "old", send=send, refresh=refresh)
                if isinstance(expected, int):
                    self.assertEqual(await result, expected)
                else:
                    with self.assertRaises(MiniMaxError) as error:
                        await result
                    if expected is None:
                        self.assertIn(LOGIN_HINT, str(error.exception))
                        self.assertIs(error.exception.__cause__, auth)
                    else:
                        self.assertIs(error.exception, expected)
                calls = [call("cn", "old")]
                if len(responses) == 2:
                    calls.append(call("global", "new"))
                self.assertEqual(send.await_args_list, calls)
                if refresh:
                    self.assertEqual(refresh.await_count, int(responses[0] is auth))

    async def test_call_site_contracts(self):
        requests = []

        def reply(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(401, json={})
            return httpx.Response(status, json={"data": []})

        client = MiniMaxClient(api_key="never-fallback")
        await client._client.aclose()
        client._client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        creds, refresh = AsyncMock(), AsyncMock()
        matrix = MatrixAPI(client, creds, refresh)
        account = MiniMaxCodeAccount(client, creds, refresh)
        for api, invoke in (
            ("matrix", lambda: matrix.image_reverse_search("https://example.com/image")),
            ("signed", account.signin_claim),
            ("credit", account.credit_pool),
            ("remains", lambda: account.remains(" group ")),
        ):
            for initial, refreshed, status in (("", "", 401), ("old", "", 401), ("old", "new", 403), ("old", "new", 200)):
                with self.subTest(api=api, initial=initial, refreshed=refreshed, status=status):
                    requests.clear()
                    creds.return_value = "cn", initial
                    refresh.return_value = "global", refreshed
                    refresh.reset_mock()
                    if status == 200:
                        await invoke()
                    else:
                        with self.assertRaises(MiniMaxError) as error:
                            await invoke()
                        exc = error.exception
                        self.assertIs(exc.category, ErrorCategory.AUTH)
                        if not initial or (not refreshed and api == "matrix"):
                            self.assertEqual(str(exc), LOGIN_HINT)
                        elif not refreshed or api == "matrix":
                            self.assertEqual(str(exc), "登录凭据已失效。" + LOGIN_HINT)
                            self.assertEqual(exc.__cause__.http_status, status)
                        else:
                            self.assertEqual(exc.http_status, 403)
                            self.assertNotIn(LOGIN_HINT, str(exc))
                    self.assertEqual(refresh.await_count, int(bool(initial)))
                    self.assertEqual(len(requests), int(bool(initial)) + int(bool(refreshed)))
                    hosts = ("agent.minimax.cn", "agent.minimax.io") if api in ("matrix", "signed") else ("www.minimaxi.com", "platform.minimax.io")
                    for i, req in enumerate(requests):
                        self.assertEqual(req.url.host, hosts[i])
                        self.assertEqual(req.headers["authorization"], "Bearer " + (initial, refreshed)[i])
                        self.assertEqual(req.url.path, requests[0].url.path)
                        for name in ("yy", "x-signature", "x-timestamp"):
                            self.assertEqual(name in req.headers, api in ("signed", "credit"))
                        if api == "signed":
                            self.assertEqual(req.url.params["sys_language"], ("zh", "en")[i])
                            self.assertEqual(req.url.params["is_desktop"], "1")
                            self.assertEqual(json.loads(req.content), {})
                        elif api == "remains":
                            self.assertEqual(req.headers["x-group-id"], "group")
                            self.assertEqual(dict(req.url.params), {"business": "Agent", "device_platform": "desktop"})
                        else:
                            self.assertFalse(req.url.query)
                            if api == "matrix":
                                self.assertEqual(req.headers["user-agent"], "MiniMaxAgent")
                                self.assertEqual(json.loads(req.content), {"image_url": "https://example.com/image"})
