"""Matrix 工具的参数解析和协议。"""

import httpx

from tests.offline import OfflineAsyncTestCase, OfflineTestCase


class CommandTests(OfflineTestCase):
    def test_parse_music_command(self):
        from astrbot_plugin_mmx_cli_tool.mmx.direct_command_args import (
            DirectCommandError,
            parse_music_command,
        )

        args = parse_music_command("史诗 管弦乐 --lyrics 前进吧 --format wav")
        self.assertEqual("史诗 管弦乐", args.prompt)
        self.assertEqual("前进吧", args.lyrics)
        self.assertEqual("wav", args.audio_format)
        with self.assertRaises(DirectCommandError):
            parse_music_command("")
        with self.assertRaises(DirectCommandError):
            parse_music_command("x --format flac")
        with self.assertRaises(DirectCommandError):
            parse_music_command("x --format pcm")  # 裸 PCM 平台无法播放，已移除

    def test_parse_image_search_command(self):
        from astrbot_plugin_mmx_cli_tool.mmx.direct_command_args import (
            DirectCommandError,
            parse_image_search_command,
        )

        args = parse_image_search_command("可爱的猫 --n 5")
        self.assertEqual("可爱的猫", args.query)
        self.assertEqual(5, args.n)
        args = parse_image_search_command("狗")
        self.assertEqual(3, args.n)
        with self.assertRaises(DirectCommandError):
            parse_image_search_command("")
        with self.assertRaises(DirectCommandError):
            parse_image_search_command("x --n 9")


class MatrixAPITests(OfflineAsyncTestCase):
    """Matrix 网关协议层：Bearer 注入、错误展开、401 刷新重试。"""

    def _api(self, outcomes, creds=("cn", "tok1"), refresher=None):
        from astrbot_plugin_mmx_cli_tool.mmx.matrix import MatrixAPI

        class _FakeClient:
            def __init__(self):
                self.requests: list[dict] = []

            async def request(self, method, url, **kwargs):
                self.requests.append({"method": method, "url": url, **kwargs})
                outcome = outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        client = _FakeClient()
        api = MatrixAPI(
            client,
            lambda: _async_return(creds),
            refresher,
        )
        return api, client

    async def test_no_credential_gives_login_hint(self):
        from astrbot_plugin_mmx_cli_tool.mmx.errors import ErrorCategory, MiniMaxError

        api, client = self._api([], creds=("cn", ""))
        with self.assertRaises(MiniMaxError) as ctx:
            await api.image_reverse_search("https://x.example.com/a.jpg")
        self.assertEqual(ErrorCategory.AUTH, ctx.exception.category)
        self.assertIn("/mmx login", str(ctx.exception))
        self.assertEqual([], client.requests)

    async def test_bearer_injection_and_payload(self):
        api, client = self._api([httpx.Response(200, json={"data": [{"title": "t"}]})])
        items = await api.image_reverse_search("https://x.example.com/a.jpg")
        self.assertEqual([{"title": "t"}], items)
        req = client.requests[0]
        self.assertEqual("tok1", req["api_key_override"])
        self.assertEqual(
            "https://agent.minimax.cn/mavis/api/v1/mcp/image_reverse_search", req["url"]
        )
        self.assertEqual({"image_url": "https://x.example.com/a.jpg"}, req["body"])

    async def test_402_quota_and_business_code(self):
        from astrbot_plugin_mmx_cli_tool.mmx.errors import ErrorCategory, MiniMaxError

        api, _ = self._api([httpx.Response(200, json={"code": 402, "message": "x"})])
        with self.assertRaises(MiniMaxError) as ctx:
            await api.image_reverse_search("https://x.example.com/a.jpg")
        self.assertEqual(ErrorCategory.QUOTA, ctx.exception.category)

        api2, _ = self._api([httpx.Response(200, json={"code": 5001, "message": "bad"})])
        with self.assertRaises(MiniMaxError) as ctx:
            await api2.image_reverse_search("https://x.example.com/a.jpg")
        self.assertEqual(ErrorCategory.GENERAL, ctx.exception.category)
        self.assertIn("5001", str(ctx.exception))


async def _async_return(value):
    return value
