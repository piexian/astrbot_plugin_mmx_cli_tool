"""在 HTTP 边界验证原生服务的 Matrix 调用，不使用真实账号。"""

import asyncio
import json
import tempfile
import unittest

from tests.offline import OfflineAsyncTestCase
from pathlib import Path
from unittest.mock import patch

import httpx

from support import WebApiContext, plugin_modules


class MatrixServiceTests(OfflineAsyncTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.main, _ = self.enterContext(plugin_modules(self.root))
        self.requests = []
        self.reply = self.respond
        self.results = [{"images": [{"image_url": "https://cdn.invalid/a.jpg"}]}]
        self.matches = [{"title": "出处", "link": "https://example.invalid/page"}]
        self.audio = {"output_url": "https://cdn.invalid/track", "duration": 3}
        client = httpx.AsyncClient
        with patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: client(
                transport=httpx.MockTransport(self.dispatch), **kw
            ),
        ):
            self.plugin = self.main.Main(
                WebApiContext(), {"auto_create_provider_source": False}
            )
        self.addAsyncCleanup(self.plugin.terminate)
        await self.plugin.initialize()
        self.service = self.plugin._service

    async def dispatch(self, request):
        self.requests.append(request)
        return await self.reply(request)

    def sent(self):
        return [
            (r.url.path.rsplit("/", 1)[-1], r.headers.get("authorization"))
            for r in self.requests
        ]

    async def respond(self, request):
        if request.method == "PUT" and str(request.url) == "https://oss.invalid/upload":
            return httpx.Response(200)
        self.assertEqual("POST", request.method)
        self.assertEqual("Bearer offline-oauth", request.headers["authorization"])
        prefix = "https://agent.minimax.cn/mavis/api/v1/mcp/"
        self.assertTrue(str(request.url).startswith(prefix))
        tool = str(request.url).removeprefix(prefix)
        payload = {
            "images_search_and_download": {"results": self.results},
            "image_reverse_search": {"data": self.matches},
            "batch_text_to_music": {"success_items": [self.audio]},
            "batch_text_to_audio": {"success_items": [self.audio]},
            "image_synthesize": {
                "success_items": [{"output_url": "https://cdn.invalid/img"}]
            },
            "get_upload_url": {
                "put_url": "https://oss.invalid/upload",
                "cdn_url": "https://cdn.invalid/img",
            },
        }[tool]
        return httpx.Response(200, json={"code": 0, **payload})

    def login(self, access="offline-oauth", *, epoch="login-a"):
        from astrbot_plugin_mmx_cli_tool.mmx.oauth import OAuthToken

        self.plugin._token_store.save(
            OAuthToken(access, f"{epoch}-refresh", expires_at=9e9, login_epoch=epoch)
        )

    async def test_oauth_only_returns_matrix_results_and_keeps_open_platform_gated(
        self,
    ):
        self.login()
        with self.assertRaises(TimeoutError):
            await self.service.wait_ready(0)
        self.assertEqual("missing_api_key", (await self.service.get_status())["reason"])
        self.assertEqual(
            self.results,
            await self.service.search_images("猫", prompt="黑猫", providers=["web"]),
        )
        self.assertEqual(
            self.matches,
            await self.service.reverse_search_image("https://cdn.invalid/a.jpg"),
        )
        self.assertEqual(
            self.audio,
            await self.service.generate_music("雨", lyrics="窗外", audio_format="wav"),
        )
        self.assertEqual(self.audio, await self.service.generate_sound_effect("风"))
        image = await self.service.generate_image("树")
        self.assertEqual("matrix", image["meta"]["route"])
        self.assertEqual(
            [
                (r.url.path.rsplit("/", 1)[-1], json.loads(r.content))
                for r in self.requests[:4]
            ],
            [
                (
                    "images_search_and_download",
                    {
                        "queries": [{"query": "猫", "prompt": "黑猫"}],
                        "providers": ["web"],
                    },
                ),
                ("image_reverse_search", {"image_url": "https://cdn.invalid/a.jpg"}),
                (
                    "batch_text_to_music",
                    {
                        "requests": [
                            {
                                "prompt": "雨",
                                "lyrics": "窗外",
                                "format": "wav",
                                "output_file": "slot_0.wav",
                            }
                        ]
                    },
                ),
                (
                    "batch_text_to_audio",
                    {"requests": [{"prompt": "风", "output_file": "slot_0.mp3"}]},
                ),
            ],
        )
        for method, args, options in (
            (self.service.generate_image, ("树",), {"model": "image-01"}),
            (self.service.generate_image, ("树",), {"model": "MiniMax-H3-Image"}),
            (self.service.generate_video, ("树",), {}),
            (self.service.get_quota, (), {}),
            (self.service.transcribe, ("clip.mp3",), {}),
            (self.service.search, ("树",), {}),
        ):
            with (
                self.subTest(method=method.__name__, options=options),
                self.assertRaisesRegex(RuntimeError, "not_ready"),
            ):
                await method(*args, **options)
        self.assertEqual(5, len(self.requests))

    async def test_logged_out_rejects_all_four_even_with_static_key(self):
        (self.plugin._plugin_data_dir / "tiny.png").write_bytes(b"image")
        for keys in ([], ["offline-open"]):
            self.plugin._static_keys = keys
            await self.plugin._sync_login_key()
            for method, value in (
                (self.service.search_images, "猫"),
                (self.service.reverse_search_image, "tiny.png"),
                (self.service.generate_music, "雨"),
                (self.service.generate_sound_effect, "风"),
            ):
                with (
                    self.subTest(method=method.__name__, configured=bool(keys)),
                    self.assertRaisesRegex(self.main.MiniMaxError, "/mmx login"),
                ):
                    await method(value)
        self.assertEqual([], self.requests)

    async def test_refresh_cannot_restore_a_logged_out_session_or_overwrite_a_new_login(
        self,
    ):
        from astrbot_plugin_mmx_cli_tool.mmx.oauth import OAuthToken

        store = self.plugin._token_store
        paths = []
        generate = "/mavis/api/v1/mcp/batch_text_to_audio"
        refresh = "/oauth2/token"

        async def respond(request):
            paths.append(request.url.path)
            if request.url.path == generate:
                return httpx.Response(401, json={"error": "unauthorized"})
            self.assertEqual(refresh, request.url.path)
            if replacement is None:
                store.clear()
            else:
                store.save(replacement)
            return grant

        self.reply = respond
        success = httpx.Response(
            200,
            json={
                "access_token": "renewed-fixture",
                "token_type": "bearer",
                "expires_in": 3600,
            },
        )
        rejected = httpx.Response(400, json={"error": "invalid_grant"})
        new_login = OAuthToken(
            "new-fixture", "new-refresh", expires_at=9e9, login_epoch="new"
        )
        for expires, replacement, grant, expected in (
            (1, None, success, [refresh]),
            (9e9, None, success, [generate, refresh]),
            (1, new_login, success, [refresh]),
            (9e9, new_login, rejected, [generate, refresh]),
        ):
            with self.subTest(
                expires=expires,
                relogin=replacement is not None,
                status=grant.status_code,
            ):
                paths.clear()
                store.save(
                    OAuthToken(
                        "old-fixture",
                        "old-refresh",
                        expires_at=expires,
                        login_epoch="old",
                    )
                )
                message = "账号已切换" if replacement else "/mmx login"
                with self.assertRaisesRegex(self.main.MiniMaxError, message):
                    await self.service.generate_sound_effect("风")
                self.assertEqual(expected, paths)
                self.assertEqual(replacement, store.load())

    async def test_401_after_switch_does_not_refresh_or_replay_for_another_login(self):
        self.plugin._static_keys = ["offline-open"]
        await self.plugin._sync_login_key()
        (self.plugin._plugin_data_dir / "tiny.png").write_bytes(b"image")
        for method, value, tool in (
            (self.service.search_images, "猫", "images_search_and_download"),
            (
                self.service.reverse_search_image,
                "https://cdn.invalid/img",
                "image_reverse_search",
            ),
            (self.service.reverse_search_image, "tiny.png", "get_upload_url"),
            (self.service.generate_music, "雨", "batch_text_to_music"),
            (self.service.generate_sound_effect, "风", "batch_text_to_audio"),
            (self.service.generate_image, "树", "image_synthesize"),
            (self.plugin._image.generate, "共享路由", "image_synthesize"),
        ):
            with self.subTest(method=method.__qualname__, tool=tool):
                self.login()
                entered, release = asyncio.Event(), asyncio.Event()

                async def respond(request):
                    if request.headers.get("authorization") == "Bearer offline-oauth":
                        entered.set()
                        await release.wait()
                        return httpx.Response(401, json={"error": "unauthorized"})
                    self.assertEqual(
                        "Bearer fixture-b", request.headers.get("authorization")
                    )
                    self.assertEqual(
                        "/mavis/api/v1/mcp/batch_text_to_audio", request.url.path
                    )
                    return httpx.Response(200, json={"success_items": [self.audio]})

                self.reply = respond
                self.requests.clear()
                old_call = asyncio.create_task(method(value))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    self.login("fixture-b", epoch="login-b")
                    self.assertEqual(
                        self.audio,
                        await self.service.generate_sound_effect("B 的新请求"),
                    )
                finally:
                    release.set()
                with self.assertRaisesRegex(self.main.MiniMaxError, "账号已切换"):
                    await asyncio.wait_for(old_call, 2)
                self.assertEqual(
                    [
                        (tool, "Bearer offline-oauth"),
                        ("batch_text_to_audio", "Bearer fixture-b"),
                    ],
                    self.sent(),
                )

    async def test_401_retries_once_with_a_refreshed_token_from_the_same_login(self):
        from urllib.parse import parse_qs

        self.login()

        async def respond(request):
            if request.url.path == "/oauth2/token":
                self.assertEqual(
                    ["login-a-refresh"],
                    parse_qs(request.content.decode())["refresh_token"],
                )
                return httpx.Response(
                    200,
                    json={
                        "access_token": "renewed-a",
                        "token_type": "bearer",
                        "expires_in": 3600,
                    },
                )
            if request.headers["authorization"] == "Bearer offline-oauth":
                return httpx.Response(401, json={"error": "unauthorized"})
            return httpx.Response(200, json={"success_items": [self.audio]})

        self.reply = respond
        self.assertEqual(self.audio, await self.service.generate_music("雨"))
        self.assertEqual(
            [
                ("batch_text_to_music", "Bearer offline-oauth"),
                ("token", None),
                ("batch_text_to_music", "Bearer renewed-a"),
            ],
            self.sent(),
        )
        self.assertEqual(
            json.loads(self.requests[0].content), json.loads(self.requests[2].content)
        )
        self.assertEqual("login-a", self.plugin._token_store.load().login_epoch)

    async def test_reverse_after_upload_continues_only_in_the_same_login(self):
        (self.plugin._plugin_data_dir / "tiny.png").write_bytes(b"image")
        for epoch in ("login-b", "login-a"):
            with self.subTest(epoch=epoch):
                self.login()
                self.requests.clear()

                async def respond(request):
                    if request.method == "PUT":
                        self.login("rotated", epoch=epoch)
                        return httpx.Response(200)
                    if request.url.path.endswith("/image_reverse_search"):
                        return httpx.Response(200, json={"data": self.matches})
                    return await self.respond(request)

                self.reply = respond
                expected = [
                    ("get_upload_url", "Bearer offline-oauth"),
                    ("upload", None),
                ]
                if epoch == "login-a":
                    self.assertEqual(
                        self.matches,
                        await self.service.reverse_search_image("tiny.png"),
                    )
                    expected.append(("image_reverse_search", "Bearer rotated"))
                else:
                    with self.assertRaisesRegex(self.main.MiniMaxError, "账号已切换"):
                        await self.service.reverse_search_image("tiny.png")
                self.assertEqual(expected, self.sent())

    async def test_legacy_matrix_call_keeps_static_key_after_scoped_login_is_lost(self):
        self.plugin._static_keys = ["offline-open"]
        self.login()

        async def respond(request):
            if request.headers["authorization"] == "Bearer offline-oauth":
                self.plugin._token_store.clear()
                return httpx.Response(401, json={"error": "unauthorized"})
            return httpx.Response(200, json={"data": self.matches})

        self.reply = respond
        image = "https://cdn.invalid/img"
        with self.assertRaisesRegex(self.main.MiniMaxError, "/mmx login"):
            await self.service.reverse_search_image(image)
        self.assertEqual(
            self.matches, await self.plugin._matrix.image_reverse_search(image)
        )
        self.assertEqual(
            [
                ("image_reverse_search", "Bearer offline-oauth"),
                ("image_reverse_search", "Bearer offline-open"),
            ],
            self.sent(),
        )

    async def test_reverse_upload_uses_safe_path_extension_and_unsigned_oss_put(self):
        self.login()
        image = self.plugin._cache_dir / "tiny.PNG"
        image.write_bytes(b"fixture")
        self.assertEqual(
            self.matches, await self.service.reverse_search_image(str(image))
        )
        presign, put, reverse = self.requests
        self.assertEqual("get_upload_url", presign.url.path.rsplit("/", 1)[-1])
        self.assertEqual(
            {"filename": "tiny.PNG", "mime_type": "image/png", "size_bytes": 7},
            json.loads(presign.content),
        )
        self.assertEqual("PUT", put.method)
        self.assertNotIn("authorization", put.headers)
        self.assertEqual(b"fixture", put.content)
        self.assertEqual(
            {"image_url": "https://cdn.invalid/img"}, json.loads(reverse.content)
        )
        self.requests.clear()
        outside = self.root / "outside.png"
        outside.write_bytes(b"outside")
        (self.plugin._plugin_data_dir / "link.png").symlink_to(outside)
        (self.plugin._plugin_data_dir / "private.json").write_text("{}")
        for name in (str(outside), "link.png", "private.json"):
            with (
                self.subTest(path=name),
                self.assertRaises(self.main.MediaTransferError),
            ):
                await self.service.reverse_search_image(name)
        with self.assertRaises(TypeError):
            await self.service.reverse_search_image(str(outside), trusted_local=True)
        self.assertEqual([], self.requests)

    async def test_invalid_matrix_arguments_do_not_submit(self):
        self.login()
        for call, args, kwargs in (
            (self.service.search_images, (" ",), {}),
            (self.service.search_images, ("猫",), {"prompt": 3}),
            (self.service.search_images, ("猫",), {"providers": "web"}),
            (self.service.search_images, ("猫",), {"providers": [""]}),
            (self.service.reverse_search_image, (None,), {}),
            (self.service.generate_music, ("雨",), {"lyrics": 3}),
            (self.service.generate_music, ("雨",), {"audio_format": "ogg"}),
            (self.service.generate_sound_effect, (" ",), {}),
        ):
            with (
                self.subTest(method=call.__name__, kwargs=kwargs),
                self.assertRaises((ValueError, TypeError)),
            ):
                await call(*args, **kwargs)
        self.assertEqual([], self.requests)

    async def test_drain_failure_still_closes_all_clients(self):
        self.service._begin_close()
        with patch.object(
            self.service, "_drain", side_effect=RuntimeError("drain failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "drain failed"):
                await self.plugin._terminate()
        self.assertTrue(self.plugin._oauth._http.is_closed)
        self.assertTrue(self.plugin._matrix_media._http.is_closed)
        self.assertTrue(self.plugin._client._client.is_closed)
        self.assertEqual("closed", self.service._state)

    async def test_shutdown_waits_for_cancelled_matrix_call_before_closing_clients(
        self,
    ):
        self.login()
        entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def respond(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await release.wait()

        self.reply = respond
        call = asyncio.create_task(self.service.generate_music("雨"))
        await asyncio.wait_for(entered.wait(), 2)
        closing = asyncio.create_task(self.plugin.terminate())
        try:
            await asyncio.wait_for(cancelling.wait(), 2)
            with self.assertRaisesRegex(RuntimeError, "service_closed"):
                await self.service.generate_sound_effect("风")
            self.assertFalse(closing.done())
            self.assertFalse(self.plugin._client._client.is_closed)
            self.assertFalse(self.plugin._matrix_media._http.is_closed)
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await call
        await asyncio.wait_for(closing, 2)
        self.assertTrue(self.plugin._client._client.is_closed)
        self.assertTrue(self.plugin._matrix_media._http.is_closed)
        self.assertEqual(1, len(self.requests))
