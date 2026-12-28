"""H3 生成、编辑和交付的离线 HTTP 契约。"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import tempfile
import unittest

from tests.offline import OfflineAsyncTestCase
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from support import Component, Event, WebApiContext, plugin_modules

H3 = "MiniMax-H3-Image"
FAST = "MiniMax-H3-Image-Highspeed"
GENERATE = "/v1/images/generations"
EDIT = "/v1/images/edits"
URL = "https://example.invalid/猫.jpg?tag=one,image=two"
FILE_ID = "mm_file://example-file"
# 三种格式均为同一张 2×2 的合成色块。
SAMPLES = {
    ".png": "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR42mM0T5zOwMDAxMDAwMDAAAAN/gEzaj0ghAAAAABJRU5ErkJggg==",
    ".webp": "UklGRjYAAABXRUJQVlA4ICoAAACQAQCdASoCAAIAAUAmJaACdLoAA5gA/vAb3/8bx1t9be3n/FtI6FRoAAA=",
    ".jpg": (
        "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/"
        "2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAACAAIDASIAAhEBAxEB/"
        "8QAFQABAQAAAAAAAAAAAAAAAAAAAAb/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAABf/EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAMAwEAAhEDEQA/AJoA8Jf/2Q=="
    ),
}
PNG = "data:image/png;base64," + SAMPLES[".png"]


class H3ImageTests(OfflineAsyncTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        main, _ = self.enterContext(plugin_modules(self.root))
        context = WebApiContext()
        self.plugin = main.Main(
            context,
            {"api_key": ["offline-placeholder"], "default_image_model": FAST},
        )
        self.addAsyncCleanup(self.plugin.terminate)
        self.tool = next(
            tool for tool in context.llm_tools if tool.name == "mmx_generate_image"
        )
        self.api = self.plugin._image
        self.inputs = importlib.import_module(
            "astrbot_plugin_mmx_cli_tool.mmx.image_inputs"
        )
        self.api_error = main.MiniMaxError
        self.api._matrix_login = Mock(wraps=self.api._matrix_login)
        self.matrix = self.plugin._matrix.image_synthesize = AsyncMock(
            side_effect=AssertionError("unexpected Matrix generation")
        )
        self.requests = []
        self.reply = httpx.Response(200, json={"data": [{"b64_json": SAMPLES[".png"]}]})

        def respond(request):
            self.requests.append(request)
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

        await self.plugin._client._client.aclose()
        self.plugin._client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        )
        await self.plugin.initialize()
        self.plugin._token_store.save(
            main.OAuthToken(
                "offline-image", "offline-refresh", expires_at=9e9, login_epoch="image-tests"
            )
        )
        self.sdk = self.plugin._service
        self.local = self.plugin._plugin_data_dir / "tiny.png"
        self.local.write_bytes(base64.b64decode(SAMPLES[".png"]))

    def assert_post(self, path, body):
        (request,) = self.requests
        self.assertEqual(("POST", path), (request.method, request.url.path))
        self.assertEqual("application/json", request.headers["content-type"])
        self.assertEqual(body, json.loads(request.content))
        self.assertEqual(600, request.extensions["timeout"]["read"])
        self.matrix.assert_not_awaited()
        self.requests.clear()

    async def command(self, text, **event):
        return [
            reply
            async for reply in self.plugin.mmx_image(
                Event("/mmx image " + text, **event)
            )
        ]

    async def test_sdk_edits_preserve_order_and_partial_results(self):
        self.reply = httpx.Response(
            200,
            json={
                "data": [
                    {"error": {"code": "example", "message": "rejected"}},
                    {"url": URL},
                ],
                "usage": {"generated_images": 1},
                "request_id": "example-request",
            },
        )
        refs = [URL, self.local.name, FILE_ID, URL, PNG]
        result = await self.sdk.generate_image(
            "按图号编辑", reference_images=refs, n=2, resolution="2K"
        )
        self.assert_post(
            EDIT,
            {
                "model": FAST,
                "prompt": "按图号编辑",
                "n": 2,
                "response_format": "url",
                "area": "2K",
                "images": [{"image_url": v} for v in (URL, PNG, FILE_ID, URL, PNG)],
            },
        )
        self.assertEqual({"image_urls": [URL], "image_base64": []}, result["data"])
        self.assertEqual(1, result["meta"]["total_success"])
        self.assertEqual(
            [{"code": "example", "error_msg": "rejected"}],
            result["meta"]["failed_items"],
        )
        self.assertEqual({"generated_images": 1}, result["meta"]["usage"])
        self.assertEqual("example-request", result["meta"]["request_id"])
        self.api._matrix_login.assert_not_called()

    async def test_command_and_tool_submit_edits_and_deliver_local_files(self):
        cache_image = self.plugin._cache_dir / "cached.png"
        cache_image.write_bytes(self.local.read_bytes())
        expected = {
            "model": H3,
            "prompt": "edit",
            "n": 10,
            "area": "1K",
            "response_format": "b64_json",
            "images": [{"image_url": FILE_ID}, {"image_url": PNG}],
        }
        (saved,) = await self.command(
            f"edit --model {H3} --reference-image {FILE_ID} --reference-image cached.png "
            "--n 10 --area 1K --response-format base64"
        )
        self.assert_post(EDIT, expected)
        self.assertEqual(cache_image.read_bytes(), Path(saved).read_bytes())
        self.assertEqual(
            "array", self.tool.parameters["properties"]["referenceImages"]["type"]
        )
        result = json.loads(
            await self.tool.call(
                None,
                prompt="edit",
                referenceImages=[FILE_ID, self.local.name],
                n=10,
                area="1K",
                responseFormat="base64",
            )
        )
        self.assert_post(EDIT, {**expected, "model": FAST})
        self.assertTrue(result["ok"])
        self.assertEqual(1, result["count"])
        self.assertEqual(
            cache_image.read_bytes(), Path(result["file_paths"][0]).read_bytes()
        )

    async def test_single_reference_shorthands_and_legacy_wire_contract(self):
        for kwargs, image in (
            ({"subject_ref": URL}, URL),
            ({"subject_ref": PNG}, PNG),
            ({"subject_ref": "type=character,image=" + PNG}, PNG),
            ({"subject_ref": FILE_ID}, FILE_ID),
            ({"reference_images": [self.local.as_uri()]}, PNG),
            (
                {
                    "subject_reference": [
                        {"type": "character", "image_file": self.local.name}
                    ]
                },
                PNG,
            ),
        ):
            with self.subTest(kwargs=list(kwargs)):
                await self.sdk.generate_image("edit", model=H3, **kwargs)
                self.assert_post(
                    EDIT,
                    {
                        "model": H3,
                        "prompt": "edit",
                        "response_format": "url",
                        "n": 1,
                        "images": [{"image_url": image}],
                    },
                )
        await self.command(f"edit --model {H3} --subject-ref {URL}")
        self.assert_post(
            EDIT,
            {
                "model": H3,
                "prompt": "edit",
                "response_format": "url",
                "n": 1,
                "images": [{"image_url": URL}],
            },
        )
        await self.tool.call(None, prompt="edit", model=FAST, subjectRef=URL)
        self.assert_post(
            EDIT,
            {
                "model": FAST,
                "prompt": "edit",
                "response_format": "url",
                "n": 1,
                "images": [{"image_url": URL}],
            },
        )
        await self.sdk.generate_image(
            "legacy",
            model="image-01",
            subject_ref=URL,
            n=9,
            seed=0,
            width=512,
            height=512,
            aspect_ratio="1:1",
        )
        (request,) = self.requests
        self.assertEqual(
            ("POST", "/v1/image_generation"), (request.method, request.url.path)
        )
        self.assertEqual(
            {
                "model": "image-01",
                "prompt": "legacy",
                "n": 9,
                "response_format": "url",
                "prompt_optimizer": True,
                "width": 512,
                "height": 512,
                "aspect_ratio": "1:1",
                "seed": 0,
                "subject_reference": [{"type": "character", "image_url": URL}],
            },
            json.loads(request.content),
        )

    async def test_empty_conflicting_or_unconfigured_edits_never_generate(self):
        (self.local.parent / "empty.png").touch()
        for invalid in (
            [],
            None,
            "",
            URL,
            {},
            [" "],
            [{"image_url": URL}],
            [URL] * 17,
            ["data:image/png;base64,A"],
            ["data:image/png;base64,AA=A"],
            ["empty.png"],
        ):
            with self.subTest(value_type=type(invalid)), self.assertRaises(ValueError):
                await self.sdk.generate_image("edit", reference_images=invalid)
            result = json.loads(
                await self.tool.call(None, prompt="edit", referenceImages=invalid)
            )
            self.assertFalse(result["ok"])
        for kwargs in (
            {"model": "image-01"},
            {"subject_ref": URL},
            {"subject_reference": []},
            {"prompt_optimizer": False},
            {"seed": 0},
        ):
            with self.subTest(options=kwargs), self.assertRaises(ValueError):
                await self.api.generate("edit", reference_images=[FILE_ID], **kwargs)
        for default in ("", "image-01"):
            self.api._default_model = default
            with self.assertRaisesRegex(ValueError, "H3"):
                await self.sdk.generate_image("edit", reference_images=[URL])
        (error,) = await self.command(f"edit --subject-ref --reference-image {URL}")
        self.assertIn("不能同时", error)
        (error,) = await self.command(f"edit --model {H3} --reference-image=")
        self.assertIn("非空", error)
        self.assertEqual([], self.requests)
        self.matrix.assert_not_awaited()
        await self.sdk.generate_image("edit", model=H3, reference_images=[FILE_ID] * 16)
        self.assertEqual(16, len(json.loads(self.requests[0].content)["images"]))

    async def test_route_specific_counts_and_size_boundaries(self):
        for options in (
            {"n": 11},
            {"number": 1},
            {"width": 1024},
            {"width": True, "height": 1024},
            {"size": "1024x639"},
            {"size": "5001x4000"},
            {"size": "3001x1000"},
            {"size": "auto", "width": 1024, "height": 1024},
            {"size": "1024X1024"},
            {"aspect_ratio": "301:200"},
            {"aspect_ratio": "1:4"},
            {"aspect_ratio": "0:1"},
            {"prompt_optimizer": False, "aspect_ratio": "auto"},
            {"resolution": "8K"},
            {"area": "2K", "resolution": "2K"},
            {"response_format": "base64", "n": 5},
            {"size": "5000x4000", "response_format": "base64", "n": 5},
            {"prompt": "图" * 32001},
        ):
            options = {"prompt": "cat", "model": H3, **options}
            with (
                self.subTest(keys=list(options)),
                self.assertRaises((ValueError, TypeError)),
            ):
                await self.sdk.generate_image(**options)
        for dims in ({"width": 1024, "height": 1024}, {"size": "1024x1024"}):
            for conflict in (
                {"resolution": "1K"},
                {"area": "4K"},
                {"aspect_ratio": "auto"},
            ):
                for edit in ({}, {"reference_images": [FILE_ID]}):
                    with (
                        self.subTest(dims=dims, conflict=conflict, edit=bool(edit)),
                        self.assertRaises(ValueError),
                    ):
                        await self.sdk.generate_image(
                            "cat", model=H3, **dims, **conflict, **edit
                        )
        for opts in (
            {"n": 10},
            {"model": "image-01", "n": 10},
            {"model": "image-01", "width": 2720, "height": 1536},
        ):
            with self.assertRaises(ValueError):
                await self.sdk.generate_image("cat", **opts)
        self.assertEqual([], self.requests)
        self.matrix.assert_not_awaited()
        for size in ("1024x640", "5000x4000", "3000x1000", "1000x3000", "1013x1001"):
            await self.sdk.generate_image("cat", model=FAST, size=size, n=10)
            self.assert_post(
                GENERATE,
                {
                    "prompt": "cat",
                    "model": FAST,
                    "n": 10,
                    "size": size,
                    "response_format": "url",
                },
            )
        await self.sdk.generate_image(
            "cat",
            model=H3,
            size="auto",
            aspect_ratio="300:100",
            area="2K",
            prompt_optimizer=False,
        )
        self.assert_post(
            GENERATE,
            {
                "model": H3,
                "prompt": "cat",
                "n": 1,
                "size": "auto",
                "aspect_ratio": "300:100",
                "area": "2K",
                "response_format": "url",
                "disable_prompt_enhanced": True,
            },
        )

    async def test_all_image_entries_reject_outside_paths_without_reading(self):
        outside = self.root / "outside.png"
        outside.write_bytes(b"outside fixture")
        (self.local.parent / "link.png").symlink_to(outside)
        (self.plugin._cache_dir / "link.png").symlink_to(outside)
        with patch.object(
            Path, "open", side_effect=AssertionError("unexpected file read")
        ):
            for name in (
                str(outside),
                outside.as_uri(),
                "../../outside.png",
                "link.png",
            ):
                with self.subTest(path=name):
                    for kwargs in (
                        {"reference_images": [name]},
                        {"subject_ref": name},
                        {"subject_reference": [{"image_url": name}]},
                    ):
                        with self.assertRaisesRegex(ValueError, "目录"):
                            await self.sdk.generate_image("edit", **kwargs)
                    result = json.loads(
                        await self.tool.call(
                            None, prompt="edit", referenceImages=[name]
                        )
                    )
                    self.assertFalse(result["ok"])
                    self.assertIn("目录", result["error"])
                    (error,) = await self.command(f'edit --reference-image "{name}"')
                    self.assertIn("目录", error)
            (error,) = await self.command(
                "edit --subject-ref", messages=[Component(path=str(outside))]
            )
            self.assertIn("目录", error)
        self.assertEqual([], self.requests)
        self.matrix.assert_not_awaited()

    async def test_edit_budget_counts_final_json_and_bounds_local_reads(self):
        prompt = '改"图\n'
        refs = [URL, PNG, self.local.name, FILE_ID]
        expected = {
            "model": FAST,
            "prompt": prompt,
            "n": 1,
            "response_format": "url",
            "images": [{"image_url": v} for v in (URL, PNG, PNG, FILE_ID)],
        }
        exact = len(httpx.Request("POST", EDIT, json=expected).content)
        with patch.object(self.inputs, "H3_EDIT_MAX_BYTES", exact):
            await self.sdk.generate_image(prompt, reference_images=refs)
            self.assertEqual(exact, len(self.requests[0].content))
            self.assert_post(EDIT, expected)
        with (
            patch.object(self.inputs, "H3_EDIT_MAX_BYTES", exact - 1),
            self.assertRaisesRegex(ValueError, "64 MiB"),
        ):
            await self.sdk.generate_image(prompt, reference_images=refs)
        with (
            patch.object(self.inputs, "H3_EDIT_MAX_BYTES", 300),
            patch.object(
                Path, "open", side_effect=AssertionError("over-budget file opened")
            ),
        ):
            for images in ([PNG, self.local.name], [PNG] * 3):
                with self.assertRaisesRegex(ValueError, "64 MiB"):
                    await self.sdk.generate_image(prompt, reference_images=images)
        self.assertEqual([], self.requests)

    async def test_sdk_rechecks_state_after_resolving_images(self):
        module = importlib.import_module(self.api.__class__.__module__)
        resolve = module.h3_edit_images
        for closing in (False, True):
            started, resume = asyncio.Event(), asyncio.Event()

            async def paused(*args):
                images = await resolve(*args)
                started.set()
                await resume.wait()
                return images

            with patch.object(module, "h3_edit_images", paused):
                task = asyncio.create_task(
                    self.sdk.generate_image("edit", reference_images=[self.local.name])
                )
                await asyncio.wait_for(started.wait(), timeout=2)
                if closing:
                    self.sdk._begin_close()
                else:
                    self.sdk._set_configured(False)
                resume.set()
                with self.assertRaisesRegex(
                    RuntimeError, "service_closed" if closing else "not_ready"
                ):
                    await task
                self.assertEqual([], self.requests)
            if not closing:
                self.sdk._set_configured(True)
                with self.assertRaises(TypeError):
                    await self.sdk.generate_image(
                        "edit", reference_images=[FILE_ID], _before_submit=lambda: None
                    )
                self.assertEqual([], self.requests)

    async def test_failed_paid_routes_never_replay(self):
        for self.reply in (
            httpx.ReadTimeout("synthetic timeout"),
            httpx.Response(500, json={"error": {"message": "failed"}}),
            httpx.Response(
                200,
                json={"data": [{"error": {"code": "example", "message": "rejected"}}]},
            ),
        ):
            for options, path in (
                ({}, GENERATE),
                ({"reference_images": [FILE_ID]}, EDIT),
            ):
                with (
                    self.subTest(path=path),
                    self.assertRaises((httpx.TimeoutException, self.api_error)),
                ):
                    await self.sdk.generate_image("cat", model=FAST, **options)
                self.assertEqual(
                    [("POST", path)],
                    [(req.method, req.url.path) for req in self.requests],
                )
                self.requests.clear()
        self.matrix.assert_not_awaited()
        self.matrix.side_effect = httpx.ReadTimeout("synthetic Matrix timeout")
        with self.assertRaises(httpx.ReadTimeout):
            await self.sdk.generate_image("cat")
        self.matrix.assert_awaited_once()
        self.assertEqual([], self.requests)

    async def test_http_previews_hide_media_without_altering_requests_or_results(self):
        logs = importlib.import_module(
            "astrbot_plugin_mmx_cli_tool.mmx.runtime_logs"
        ).RuntimeLogHub()
        logs.update_settings({"http_include_body": True})
        self.plugin._client.set_http_observer(logs.record_http)
        signed = "https://sample-user:sample-pass@example.invalid/result?download=example-signature"
        inline = "data:image/png;base64,YWJj"
        for field, value, options in (
            (
                "url",
                signed,
                {"reference_images": [signed, inline], "response_format": "url"},
            ),
            ("b64_json", SAMPLES[".webp"], {"response_format": "base64"}),
        ):
            self.reply = httpx.Response(
                200, json={"data": [{field: value}], "usage": {"generated_images": 1}}
            )
            result = await self.sdk.generate_image("edit", model=H3, **options)
            request = self.requests.pop()
            if field == "url":
                self.assertEqual(
                    [{"image_url": signed}, {"image_url": inline}],
                    json.loads(request.content)["images"],
                )
                self.assertEqual([signed], result["data"]["image_urls"])
            else:
                self.assertEqual([value], result["data"]["image_base64"])
            entry = logs.snapshot(category="http")["entries"][0]["http"]
            preview = entry["request_body"] + entry["response_body"]
            for omitted in (
                "sample-user",
                "sample-pass",
                "example-signature",
                "YWJj",
                SAMPLES[".webp"],
            ):
                self.assertNotIn(omitted, preview)
            self.assertEqual(H3, json.loads(entry["request_body"])["model"])
            self.assertEqual(
                "[MEDIA_OMITTED]", json.loads(entry["response_body"])["data"][0][field]
            )

    async def test_h3_saved_suffix_matches_bytes_for_base64_and_download(self):
        client_class = httpx.AsyncClient
        for suffix, encoded in SAMPLES.items():
            content = base64.b64decode(encoded)
            for field in ("b64_json", "url"):
                with self.subTest(suffix=suffix, field=field):
                    self.reply = httpx.Response(
                        200,
                        json={
                            "data": [{field: encoded if field == "b64_json" else URL}]
                        },
                    )
                    result = await self.sdk.generate_image(
                        "edit",
                        reference_images=[FILE_ID],
                        response_format="base64" if field == "b64_json" else "url",
                    )
                    downloads = []

                    def serve(request):
                        downloads.append(request.method)
                        return httpx.Response(200, content=content)

                    with patch.object(
                        httpx,
                        "AsyncClient",
                        side_effect=lambda: client_class(
                            transport=httpx.MockTransport(serve)
                        ),
                    ):
                        (saved,) = await self.api.save(
                            result, out_dir=str(self.root / "out")
                        )
                    self.assertEqual(suffix, Path(saved).suffix)
                    self.assertEqual(content, Path(saved).read_bytes())
                    self.assertEqual(["GET"] if field == "url" else [], downloads)
