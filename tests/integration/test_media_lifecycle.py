"""媒体工具、登录轮询与插件卸载的离线回归。"""

import asyncio
import json
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tests.integration.host import HostCase, delivery, event, main, new_context


class BackgroundMediaTests(HostCase):
    def plugin(self, **config):
        plugin = main.Main(
            new_context(), {"auto_create_provider_source": False, **config}
        )
        self.addAsyncCleanup(plugin.terminate)
        return plugin

    async def test_unload_drains_media_and_rejects_stale_tools(self):
        plugin = self.plugin()
        tools = {tool.name: tool for tool in plugin.context.provider_manager.llm_tools.func_list}
        calls = {
            "mmx_generate_image": {"prompt": "image"},
            "mmx_generate_music": {"prompt": "music"},
            "mmx_generate_sound_effect": {"prompt": "sound"},
            "mmx_generate_video": {"prompt": "video"},
            "mmx_video_task_wait": {"taskId": "remote"},
        }
        entered = {name: asyncio.Event() for name in calls}
        cancelling = {name: asyncio.Event() for name in calls}
        release = asyncio.Event()

        async def hold(name, *args, **kwargs):
            entered[name].set()
            try:
                await asyncio.Future()
            finally:
                cancelling[name].set()
                await release.wait()

        plugin._image.generate = AsyncMock(return_value={"data": {"image_urls": []}})
        plugin._image.save = partial(hold, "mmx_generate_image")
        plugin._matrix.batch_text_to_music = AsyncMock(
            return_value={"output_url": "music"}
        )
        plugin._matrix_media.download_to_file = partial(hold, "mmx_generate_music")
        plugin._matrix.batch_text_to_audio = partial(hold, "mmx_generate_sound_effect")
        plugin._video.generate = partial(hold, "mmx_generate_video")
        plugin._video.wait_for_completion = partial(hold, "mmx_video_task_wait")
        context = object()
        active = [
            asyncio.create_task(tools[name].call(context, **args))
            for name, args in calls.items()
        ]
        other = self.plugin()
        other_started, other_release = asyncio.Event(), asyncio.Event()

        async def other_image(**kwargs):
            other_started.set()
            await other_release.wait()
            return {"data": {}}

        other._image.generate = other_image
        image = next(
            tool
            for tool in other.context.provider_manager.llm_tools.func_list
            if tool.name == "mmx_generate_image"
        )
        unrelated = asyncio.create_task(image.call(context, prompt="other"))
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(
                    other_started.wait(), *(e.wait() for e in entered.values())
                )
                closing = asyncio.create_task(plugin.terminate())
                await asyncio.gather(*(e.wait() for e in cancelling.values()))
                self.assertFalse(closing.done())
                self.assertFalse(plugin._client._client.is_closed)
                for name, args in calls.items():
                    with self.assertRaises(asyncio.CancelledError):
                        await tools[name].call(context, **args)
                release.set()
                await closing
                self.assertTrue(all(t.cancelled() for t in active))
                self.assertFalse(unrelated.done())
                other_release.set()
                self.assertTrue(json.loads(await unrelated)["ok"])
        finally:
            release.set()
            other_release.set()
            for task in active:
                if not task.done():
                    task.cancel()
            await plugin.terminate()
            await asyncio.gather(*active, unrelated, return_exceptions=True)

    async def test_unload_joins_signin_and_quota_workers_before_closing_clients(self):
        plugin = self.plugin(auto_signin=True, api_key=["offline-1", "offline-2"])
        entered = [asyncio.Event(), asyncio.Event()]
        cancelling = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()

        async def worker(index):
            entered[index].set()
            try:
                await asyncio.Future()
            finally:
                cancelling[index].set()
                await release.wait()

        plugin._auto_signin_loop = partial(worker, 0)
        plugin._key_quota_loop = partial(worker, 1)
        await self.initialize(plugin)
        workers = plugin._auto_signin_task, plugin._key_quota_task
        try:
            async with asyncio.timeout(5):
                await asyncio.gather(*(e.wait() for e in entered))
                close = asyncio.create_task(plugin.terminate())
                await asyncio.gather(*(e.wait() for e in cancelling))
                self.assertFalse(close.done())
                self.assertFalse(plugin._client._client.is_closed)
                self.assertFalse(plugin._oauth._http.is_closed)
                release.set()
                await close
        finally:
            release.set()
        self.assertTrue(all(task.cancelled() for task in workers))
        plugin._ensure_key_quota_task()
        self.assertIsNone(plugin._key_quota_task)
        self.assertTrue(plugin._client._client.is_closed)

    async def test_logout_or_unload_invalidates_pending_authorization_and_joins_poll(
        self,
    ):
        from astrbot.api.web import PluginRequest, bind_request_context
        from starlette.requests import Request
        from astrbot_plugin_mmx_cli_tool.mmx.oauth import DeviceAuthInfo, OAuthToken

        request = Request({"type": "http", "path": "/oauth/start", "method": "POST", "headers": [], "query_string": b""})
        self.enterContext(bind_request_context(PluginRequest(request, username="tester")))
        auth = DeviceAuthInfo("device", "code", "verifier", "local", "local", 600)
        for action in ("chat_logout", "web_logout", "unload"):
            with self.subTest(action=action):
                plugin = self.plugin()
                await self.initialize(plugin)
                web = plugin._web_api
                poll_entered, poll_cancelled, release = (
                    asyncio.Event(),
                    asyncio.Event(),
                    asyncio.Event(),
                )
                start_entered, start_release = asyncio.Event(), asyncio.Event()

                async def late_token(*args, **kwargs):
                    poll_entered.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        poll_cancelled.set()
                        await release.wait()
                        return OAuthToken("obsolete", "obsolete", 9e9)

                async def late_start(*args):
                    start_entered.set()
                    await start_release.wait()
                    return auth

                async def logout_command():
                    return [reply async for reply in plugin.mmx_logout(event())]

                plugin._oauth.start_device_authorization = AsyncMock(return_value=auth)
                plugin._oauth.poll_device_token = AsyncMock(side_effect=late_token)
                started = await web._oauth_start_payload()
                poll = web._login_sessions[started["session_id"]].task
                plugin._oauth.start_device_authorization = late_start
                pending = asyncio.create_task(web._handle_oauth_start())
                try:
                    async with asyncio.timeout(5):
                        await asyncio.gather(poll_entered.wait(), start_entered.wait())
                        stop = {
                            "chat_logout": logout_command,
                            "web_logout": web._oauth_logout_payload,
                            "unload": plugin.terminate,
                        }[action]
                        stopping = asyncio.create_task(stop())
                        await poll_cancelled.wait()
                        self.assertFalse(stopping.done())
                        self.assertFalse(plugin._oauth._http.is_closed)
                        release.set()
                        await stopping
                        start_release.set()
                        self.assertEqual(409, (await pending).status_code)
                        self.assertTrue(poll.done())
                        self.assertFalse(web._login_sessions)
                        self.assertIsNone(plugin._token_store.load())
                        plugin._oauth.poll_device_token.assert_awaited_once()
                finally:
                    release.set()
                    start_release.set()
                    await plugin.terminate()
                    await asyncio.gather(pending, return_exceptions=True)

    async def test_concurrent_audio_files_preserve_each_calls_bytes(self):
        plugin = self.plugin()
        tools = {t.name: t for t in plugin.context.provider_manager.llm_tools.func_list}

        async def audio(prompt, *args):
            return {"output_url": f"https://media.example/{prompt}"}

        async def speech(*, text, **kwargs):
            return {"data": {"audio": text.encode().hex()}}

        plugin._matrix.batch_text_to_music = plugin._matrix.batch_text_to_audio = audio
        plugin._speech.synthesize = speech
        await plugin._matrix_media._http.aclose()
        plugin._matrix_media._http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=req.url.path[1:].encode())
            )
        )

        async def generate(kind, label, command):
            if command:
                method = getattr(plugin, f"mmx_{kind}")
                source = event(f"mmx {kind} {label}")
                replies = [r async for r in method(source)]
                if kind == "music":
                    self.assertEqual(1, len(replies))
                    replies = [await delivery(source)]
                return Path(replies[-1].chain[0].file)
            name = {
                "music": "mmx_generate_music",
                "sfx": "mmx_generate_sound_effect",
                "speech": "mmx_speech_synthesize",
            }[kind]
            args = {"text" if kind == "speech" else "prompt": label}
            return Path(json.loads(await tools[name].call(None, **args))["file_path"])

        inputs = [
            (kind, f"{kind}-{i}", i < 2)
            for kind in ("music", "sfx", "speech")
            for i in range(4)
        ]
        with patch("time.time", return_value=1_700_000_000):
            paths = await asyncio.gather(*(generate(*args) for args in inputs))
        self.assertEqual(len(inputs), len(set(paths)))
        for (_, label, _), path in zip(inputs, paths):
            self.assertEqual(plugin._cache_dir, path.parent)
            self.assertEqual(label.encode(), path.read_bytes())
