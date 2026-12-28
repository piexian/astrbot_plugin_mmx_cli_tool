"""H3/V1 视频入口在 HTTP 边界上的离线回归。"""

from __future__ import annotations

import json
import tempfile
import unittest

from tests.offline import OfflineAsyncTestCase
from pathlib import Path
from unittest.mock import patch

import httpx

from support import Event, MediaCommandEvent, WebApiContext, plugin_modules

CN = "https://api.minimax.cn"
GLOBAL = "https://api.minimax.io"
H3 = "MiniMax-H3"
TASK = "424010985738629"
CDN = "https://media.example/result.mp4"
IMAGE = "https://media.example/frame.png"
VIDEO = "https://media.example/ref.mp4"
AUDIO = "https://media.example/ref.wav"
V2_QUERY = f"/v2/query/video_generation/{TASK}"
V1_QUERY = f"/v1/query/video_generation?task_id={TASK}"


class VideoTests(OfflineAsyncTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.main, _ = self.enterContext(plugin_modules(root))
        self.requests = []
        self.statuses = []
        self.flat = False
        real_client = httpx.AsyncClient
        self.enterContext(patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(self.respond), **kw),
        ))
        self.plugin = await self.start_plugin()
        self.api = self.plugin._video
        self.sdk = self.plugin._service
        self.tools = {tool.name: tool for tool in self.plugin.context.llm_tools}

    async def start_plugin(self, **defaults):
        config = {
            "api_key": ["test-key"], "region": "global", "base_url": CN,
            "default_video_model": H3 + "-Lite", "default_video_sef_model": H3 + "-Max",
            "default_video_subject_model": "", **defaults,
        }
        plugin = self.main.Main(WebApiContext(), config)
        self.addAsyncCleanup(plugin.terminate)
        await plugin.initialize()
        return plugin

    def respond(self, request):
        self.requests.append(request)
        method, path = request.method, request.url.path
        if method == "POST" and path in ("/v1/video_generation", "/v2/video_generation"):
            return httpx.Response(200, json={"task_id": TASK})
        if method == "GET" and path == V2_QUERY:
            status = self.statuses.pop(0) if self.statuses else "succeeded"
            task = {"id": TASK, "status": status}
            if status == "succeeded":
                task["content"] = {"url": CDN}
            return httpx.Response(200, json=task if self.flat else {"task": task})
        if method == "GET" and path == "/v1/query/video_generation":
            return httpx.Response(200, json={"status": "Success", "file_id": "f1"})
        if method == "GET" and path == "/v1/files/retrieve":
            return httpx.Response(200, json={"file": {"download_url": CDN}})
        if method == "GET" and str(request.url) == CDN:
            self.assertNotIn("authorization", request.headers)
            return httpx.Response(200, content=b"video-fixture")
        raise AssertionError(f"Unexpected request: {method} {request.url}")

    def assert_urls(self, *expected):
        self.assertEqual(list(expected), [(r.method, str(r.url)) for r in self.requests])

    async def test_regional_model_matrix_on_wire(self):
        selected = []

        async def key_for(model):
            selected.append(model)
            return "test-key", 0

        self.plugin._client.set_key_getter(key_for)
        for base in (CN, GLOBAL):
            self.plugin._client.set_credentials("test-key", base)
            models = [
                (H3, ("2K", "768P") if base == CN else ("2K", "768P", "480P"), 4),
                (H3 + "-Highspeed", ("768P", "480P"), 4),
                (H3 + "-Lite", ("768P", "480P"), 4),
                (H3 + "-Max", ("768P", "480P"), 5),
            ]
            if base == GLOBAL:
                models.extend([
                    (H3 + "-Max-Turbo", ("768P", "480P"), 5),
                    (H3 + "-MG", ("768P", "2K"), 4),
                    (H3 + "-NC", ("768P", "480P"), 4),
                ])
            for model, resolutions, minimum in models:
                with self.subTest(base=base, model=model):
                    for resolution in (None, "480P", "768P", "2K"):
                        self.requests.clear()
                        if resolution is not None and resolution not in resolutions:
                            with self.assertRaisesRegex(ValueError, "resolution"):
                                await self.api.generate("scene", model=model, resolution=resolution)
                            self.assert_urls()
                            continue
                        task = await self.api.generate(
                            "scene", model=model, resolution=resolution, duration=minimum
                        )
                        self.assertEqual({"task_id": TASK}, task)
                        self.assert_urls(("POST", base + "/v2/video_generation"))
                        self.assertEqual({
                            "model": model, "duration": minimum, "resolution": resolution or resolutions[0],
                            "ratio": "16:9", "content": [{"type": "text", "text": "scene"}],
                        }, json.loads(self.requests[0].content))
                        self.assertEqual(model, selected[-1])
                    self.requests.clear()
                    for duration in (minimum - 1, 16):
                        with self.assertRaisesRegex(ValueError, "duration"):
                            await self.api.generate("scene", model=model, duration=duration)
                    self.assert_urls()
                    await self.api.generate("scene", model=model, duration=15)
                    self.assertEqual(15, json.loads(self.requests[0].content)["duration"])
                    self.requests.clear()
                    query = await self.sdk.get_video_task(TASK, model=model)
                    final = await self.sdk.wait_video_task(TASK, model=model, timeout=1)
                    self.assert_urls(("GET", base + V2_QUERY), ("GET", base + V2_QUERY))
                    self.assertEqual([model, model], selected[-2:])
                    self.assertEqual(query, final)
                    self.assertEqual(("succeeded", CDN), (final["status"], final["video_url"]))

    async def test_region_switch_and_non_video_models_never_fall_back_to_v1(self):
        client = self.plugin._client
        for base in (CN, "https://api.minimaxi.com", GLOBAL):
            client.set_credentials("test-key", base)
            models = [H3 + "-Image", H3 + "-Image-Highspeed"]
            if base != GLOBAL:
                models += [H3 + "-Max-Turbo", H3 + "-MG", H3 + "-NC"]
            for model in models:
                with self.subTest(base=base, model=model):
                    with self.assertRaisesRegex(ValueError, model):
                        await self.api.generate("scene", model=model)
                    with self.assertRaisesRegex(ValueError, model):
                        await self.api.get_task(TASK, model=model)
                    with self.assertRaisesRegex(ValueError, model):
                        await self.api.wait_for_completion(TASK, model=model, timeout=1)
        self.assert_urls()
        proxy = "https://api.minimax.cn.proxy.example"
        client.set_credentials("test-key", proxy)
        await self.api.generate("scene", model=H3 + "-MG")
        self.assert_urls(("POST", proxy + "/v2/video_generation"))

    async def test_ratios_depend_on_input_mode_and_model(self):
        self.plugin._client.set_credentials("test-key", GLOBAL)
        for model in (H3, H3 + "-Lite", H3 + "-NC"):
            with self.subTest(model=model):
                with self.assertRaisesRegex(ValueError, "adaptive"):
                    await self.api.generate("text", model=model, ratio="adaptive")
                for frame in ("first_frame_image", "last_frame_image"):
                    for ratio in (None, "adaptive", "9:16"):
                        await self.api.generate("frame", model=model, ratio=ratio, **{frame: IMAGE})
                        body = json.loads(self.requests[-1].content)
                        self.assertEqual("adaptive", body["ratio"])
                        self.assertEqual(frame.removesuffix("_image"), body["content"][1]["role"])
                for ratio in (None, "9:16", "adaptive"):
                    if model != H3 and ratio == "adaptive":
                        with self.assertRaisesRegex(ValueError, "adaptive"):
                            await self.api.generate("ref", model=model, reference_videos=[VIDEO], ratio=ratio)
                        continue
                    await self.api.generate("ref", model=model, reference_videos=[VIDEO], ratio=ratio)
                    expected = ratio or ("adaptive" if model == H3 else "16:9")
                    self.assertEqual(expected, json.loads(self.requests[-1].content)["ratio"])
        self.requests.clear()
        for options in (
            {"last_frame_image": IMAGE, "ratio": "7:3"},
            {"first_frame_image": IMAGE, "reference_images": [IMAGE]},
            {"subject_reference": [{"type": "character", "image": [IMAGE]}]},
        ):
            with self.assertRaises(ValueError):
                await self.api.generate("bad", model=H3 + "-Lite", **options)
        self.assert_urls()

    async def test_reference_arrays_checked_before_conversion_at_each_entry(self):
        tool = self.tools["mmx_generate_video"]
        for name, tool_name, url, limit in (
            ("reference_images", "referenceImages", IMAGE, 9),
            ("reference_videos", "referenceVideos", VIDEO, 3),
            ("reference_audios", "referenceAudios", AUDIO, 3),
        ):
            for bad in (url, "", (url,), [url] * (limit + 1), [None], [" "]):
                with self.subTest(name=name, value=bad):
                    for entry in (self.api.generate, self.sdk.generate_video):
                        with self.assertRaisesRegex(ValueError, name):
                            await entry("refs", **{name: bad})
                    reply = json.loads(await tool.call(None, prompt="refs", **{tool_name: bad}))
                    self.assertFalse(reply["ok"])
                    self.assertIn(name, reply["error"])
        self.assert_urls()
        await self.sdk.generate_video(
            "refs", reference_images=[IMAGE] * 9, reference_videos=[VIDEO] * 3, reference_audios=[AUDIO] * 3
        )
        self.assertEqual(
            [{"type": "text", "text": "refs"}]
            + [{"type": "image_url", "role": "reference_image", "image_url": {"url": IMAGE}}] * 9
            + [{"type": "video_url", "role": "reference_video", "video_url": {"url": VIDEO}}] * 3
            + [{"type": "audio_url", "role": "reference_audio", "audio_url": {"url": AUDIO}}] * 3,
            json.loads(self.requests[-1].content)["content"],
        )

    async def test_invalid_options_do_not_submit_from_any_entry(self):
        for value in ("false", "true", 0, 1, None):
            result = await self.tools["mmx_generate_video"].call(None, prompt="scene", noWait=value)
            self.assertIn("noWait 必须为布尔值", json.loads(result)["error"])
        self.assert_urls()
        for value in (True, 5.0, "5", -1, 0):
            for entry in (self.api.generate, self.sdk.generate_video):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "duration"):
                    await entry("bad", duration=value)
        for flag, options, message in (
            ("--duration 5.5", {"duration": 5.5}, "整数"),
            ("--resolution 4K", {"resolution": "4K"}, "resolution"),
            ("--model MiniMax-H3-NC", {"model": H3 + "-NC"}, "区域"),
            ("--model MiniMax-Hailuo-02 --resolution 2K", {"model": "MiniMax-Hailuo-02", "resolution": "2K"}, "H3"),
        ):
            with self.subTest(flag=flag):
                with self.assertRaisesRegex(ValueError, message):
                    await self.sdk.generate_video("bad", **options)
                result = json.loads(await self.tools["mmx_generate_video"].call(None, prompt="bad", **options))
                self.assertFalse(result["ok"])
                self.assertIn(message, result["error"])
                replies = [r async for r in self.plugin.mmx_video(Event("mmx video bad " + flag))]
                self.assertIn(message, replies[0])
        self.assert_urls()

    async def test_command_default_last_frame_polls_then_delivers_file(self):
        event = MediaCommandEvent(f"mmx video scene --last-frame {IMAGE} --duration 4 --resolution 480P --ratio 4:3")
        replies = [r async for r in self.plugin.mmx_video(event)]
        self.assertEqual(1, len(replies))
        self.assertIn("后台", replies[0])
        self.assert_urls()
        await event.background_task
        self.assert_urls(("POST", CN + "/v2/video_generation"), ("GET", CN + V2_QUERY), ("GET", CDN))
        self.assertEqual({
            "model": H3 + "-Lite", "duration": 4, "resolution": "480P", "ratio": "adaptive",
            "content": [{"type": "text", "text": "scene"},
                        {"type": "image_url", "role": "last_frame", "image_url": {"url": IMAGE}}],
        }, json.loads(self.requests[0].content))
        path = Path(event.sent[0][0].file)
        self.assertEqual(self.plugin._cache_dir, path.parent)
        self.assertEqual(b"video-fixture", path.read_bytes())

    async def test_tool_sef_default_then_query_and_download_by_url(self):
        tool = self.tools["mmx_generate_video"]
        self.assertIn("resolution", tool.parameters["properties"])
        result = json.loads(await tool.call(
            None, prompt="scene", firstFrame=IMAGE, lastFrame=IMAGE, noWait=True, resolution="480P", duration=12
        ))
        self.assertEqual((TASK, H3 + "-Max"), (result["task_id"], result["model"]))
        body = json.loads(self.requests[0].content)
        self.assertEqual((H3 + "-Max", "480P", 12), (body["model"], body["resolution"], body["duration"]))
        self.assertEqual(["first_frame", "last_frame"], [item["role"] for item in body["content"][1:]])
        query = json.loads(await self.tools["mmx_video_task_get"].call(None, taskId=TASK, model=result["model"]))
        self.assertEqual(("succeeded", CDN), (query["status"], query["video_url"]))
        saved = json.loads(await self.tools["mmx_video_download"].call(None, videoUrl=query["video_url"]))
        self.assertEqual(b"video-fixture", Path(saved["file_path"]).read_bytes())
        self.assert_urls(("POST", CN + "/v2/video_generation"), ("GET", CN + V2_QUERY), ("GET", CDN))

    async def test_wait_existing_video_uses_submission_model_without_resubmitting(self):
        submit = self.tools["mmx_generate_video"]
        wait = self.tools["mmx_video_task_wait"]
        for options, model, version, query in (
            ({"subjectImage": IMAGE}, "", "v1", V1_QUERY),
            ({}, H3 + "-Lite", "v2", V2_QUERY),
        ):
            with self.subTest(model=model):
                self.requests.clear()
                submitted = json.loads(await submit.call(None, prompt="scene", noWait=True, **options))
                self.assertEqual((TASK, model), (submitted["task_id"], submitted["model"]))
                generation = ("POST", f"{CN}/{version}/video_generation")
                self.assert_urls(generation)
                result = json.loads(await wait.call(None, taskId=TASK, model=model, pollInterval=1))
                self.assertEqual(TASK, result["task_id"])
                self.assertEqual(b"video-fixture", Path(result["file_path"]).read_bytes())
                retrieve = [("GET", CN + "/v1/files/retrieve?file_id=f1")] if version == "v1" else []
                self.assert_urls(generation, ("GET", CN + query), *retrieve, ("GET", CDN))

    async def test_wait_errors_do_not_generate_or_download(self):
        wait = self.tools["mmx_video_task_wait"]
        for args in ({}, {"taskId": " "}, {"taskId": TASK, "model": 1},
                     {"taskId": TASK, "pollInterval": False}, {"taskId": TASK, "pollInterval": -1}):
            with self.subTest(args=args):
                self.assertFalse(json.loads(await wait.call(None, **args))["ok"])
        self.assert_urls()
        self.statuses = ["failed"]
        result = json.loads(await wait.call(None, taskId=TASK))
        self.assertFalse(result["ok"])
        self.assertIn("failed", result["error"])
        self.assert_urls(("GET", CN + V2_QUERY))

    async def test_explicit_international_model_overrides_defaults_at_all_entries(self):
        self.plugin._client.set_credentials("test-key", GLOBAL)
        model = H3 + "-NC"
        command = f"mmx video scene --model {model} --resolution 480P --duration 7 --ratio 3:4 --no-wait"
        replies = [r async for r in self.plugin.mmx_video(Event(command))]
        self.assertIn(f"model={model}", replies[0])
        options = {"model": model, "resolution": "480P", "duration": 7, "ratio": "3:4"}
        tool = self.tools["mmx_generate_video"]
        submitted = json.loads(await tool.call(None, prompt="scene", noWait=True, **options))
        self.assertEqual((TASK, model), (submitted["task_id"], submitted["model"]))
        self.assertEqual({"task_id": TASK}, await self.sdk.generate_video("scene", **options))
        self.assert_urls(*[("POST", GLOBAL + "/v2/video_generation")] * 3)
        for request in self.requests:
            self.assertEqual({"content": [{"type": "text", "text": "scene"}], **options}, json.loads(request.content))
        await self.sdk.generate_video("ref", reference_images=[IMAGE])
        body = json.loads(self.requests[-1].content)
        self.assertEqual((H3 + "-Lite", 5, "768P", "16:9"),
                         (body["model"], body["duration"], body["resolution"], body["ratio"]))

    async def test_empty_specific_defaults_keep_v1_through_delivery(self):
        plugin = await self.start_plugin(default_video_sef_model="")
        tool = next(t for t in plugin.context.llm_tools if t.name == "mmx_generate_video")
        for options, fields in (
            ({"firstFrame": IMAGE, "lastFrame": IMAGE}, {"first_frame_image": IMAGE, "last_frame_image": IMAGE}),
            ({"subjectImage": IMAGE}, {"subject_reference": [{"type": "character", "image": [IMAGE]}]}),
        ):
            with self.subTest(options=options):
                self.requests.clear()
                result = json.loads(await tool.call(None, prompt="legacy", **options))
                self.assertEqual({"prompt": "legacy", **fields}, json.loads(self.requests[0].content))
                self.assertEqual(("Success", "f1"), (result["status"], result["file_id"]))
                self.assertEqual(b"video-fixture", Path(result["file_path"]).read_bytes())
                self.assert_urls(("POST", CN + "/v1/video_generation"), ("GET", CN + V1_QUERY),
                                 ("GET", CN + "/v1/files/retrieve?file_id=f1"), ("GET", CDN))
        self.requests.clear()
        await self.sdk.generate_video("V1", model="MiniMax-Hailuo-02", first_frame_image=IMAGE)
        self.assertEqual("MiniMax-Hailuo-02", json.loads(self.requests[0].content)["model"])
        await self.sdk.get_video_task(TASK, model="")
        await self.sdk.get_video_task(TASK)
        self.assert_urls(("POST", CN + "/v1/video_generation"), ("GET", CN + V1_QUERY), ("GET", CN + V2_QUERY))

    async def test_sdk_flat_polling_and_terminal_failures(self):
        self.flat = True
        self.statuses = ["queued", "running", "succeeded"]
        final = await self.sdk.wait_video_task(TASK, poll_interval=0.001, timeout=1)
        self.assertEqual((CDN, CDN), (final["content"]["url"], final["video_url"]))
        self.assert_urls(*[("GET", CN + V2_QUERY)] * 3)
        for status in ("failed", "cancelled", "expired"):
            self.statuses = [status]
            self.requests.clear()
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, status):
                await self.sdk.wait_video_task(TASK, model=H3 + "-Highspeed", timeout=1)
            self.assert_urls(("GET", CN + V2_QUERY))
