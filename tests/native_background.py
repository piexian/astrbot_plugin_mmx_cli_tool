"""用正式宿主、临时数据库和本地 HTTP fixture 验证聊天媒体后台执行。"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from tests.offline import OfflineAsyncTestCase

# 三帧 MPEG-1 Layer III 静音音频，128 kbit/s、44.1 kHz。
MP3 = (b"\xff\xfb\x90\x00" + bytes(413)) * 3


class NativeBackgroundTests(unittest.TestCase):
    def test_chat_media(self):
        checkout = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            env = {
                **os.environ, "ASTRBOT_ROOT": root, "ASTRBOT_RELOAD": "0", "HOME": root, "USERPROFILE": root,
                "ASTRBOT_DISABLE_METRICS": "1",
                "PYTHONPATH": os.pathsep.join([str(checkout.parent), *(os.path.abspath(p) for p in sys.path)]),
            }
            cases = [f"HostChecks.{name}" for name in dir(HostChecks) if name.startswith("check_")]
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "-v", *cases], cwd=root, env=env, check=True, timeout=90)


class HostChecks(OfflineAsyncTestCase):
    async def asyncSetUp(self):
        from astrbot.api.star import Context
        from astrbot.core import db_helper, sp
        from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
        from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter
        from astrbot.core.provider.func_tool_manager import FunctionToolManager
        from astrbot.core.star.star import StarMetadata, star_map
        from astrbot.core.star.star_handler import EventType, star_handlers_registry
        from astrbot.core.utils.active_event_registry import active_event_registry
        from astrbot_plugin_mmx_cli_tool.main import Main

        await db_helper.initialize()
        self.db = db_helper
        self.addAsyncCleanup(db_helper.engine.dispose)
        self.addAsyncCleanup(sp.close)
        self.manager = FunctionToolManager()
        self.adapter = WebChatAdapter({}, {}, asyncio.Queue())
        self.context = Context(
            event_queue=asyncio.Queue(), config={}, db=db_helper,
            provider_manager=SimpleNamespace(llm_tools=self.manager, provider_insts=[], inst_map={}),
            platform_manager=SimpleNamespace(platform_insts=[self.adapter]),
            astrbot_config_mgr=SimpleNamespace(get_conf=lambda umo: {}),
            conversation_manager=None, message_history_manager=None, persona_manager=None,
            knowledge_base_manager=None, cron_manager=None,
        )
        self.requests = []
        self.entered = asyncio.Queue()
        self.pause_prefix = None
        self.release = asyncio.Event()
        self.release.set()
        client = httpx.AsyncClient
        transport = httpx.MockTransport(self.respond)
        self.enterContext(patch("httpx.AsyncClient", side_effect=lambda **kw: client(transport=transport, **kw)))
        self.plugin = Main(self.context, {
            "api_key": ["fixture"], "default_video_model": "MiniMax-H3-Lite", "default_video_subject_model": "",
        })
        self.addAsyncCleanup(self.plugin.terminate)
        self.assertTrue(self.plugin._plugin_data_dir.is_relative_to(Path(os.environ["ASTRBOT_ROOT"])))
        self.original = self.manager.get_func("mmx_generate_video")
        self.owner = StarMetadata(author="piexian", name="astrbot_plugin_mmx_cli_tool", star_cls=self.plugin)
        self.enterContext(patch.dict(star_map, {self.original.handler_module_path: self.owner}))
        hooks = star_handlers_registry.get_handlers_by_event_type(EventType.OnUsingLLMToolEvent, only_activated=False)
        hook = next(h for h in hooks if h.handler is Main.mark_background_media)
        self.enterContext(patch.object(hook, "handler", self.plugin.mark_background_media))
        self.executor = FunctionToolExecutor
        self.registry = active_event_registry
        self.register = self.enterContext(patch.object(
            self.registry, "register_background_task", wraps=self.registry.register_background_task,
        ))
        self.wake = self.enterContext(patch(
            "astrbot.core.astr_agent_runtime.tool_executor.wake_main_agent", new_callable=AsyncMock,
        ))

    async def respond(self, request):
        path = request.url.path
        self.requests.append(request)
        self.entered.put_nowait(path)
        if self.pause_prefix is None or path.startswith(self.pause_prefix):
            await self.release.wait()
        if request.method == "POST":
            body = json.loads(request.content)
            if path == "/mavis/api/v1/mcp/batch_text_to_music":
                prompt = body["requests"][0]["prompt"]
                if prompt == "error":
                    return httpx.Response(200, json={"failed_items": [{"error_msg": "fixture-error"}]})
                return httpx.Response(200, json={"success_items": [{"output_url": f"https://cdn.example/{prompt}.mp3"}]})
            if path == "/v1/video_generation":
                return httpx.Response(200, json={"task_id": body["prompt"]})
            if path == "/v2/video_generation":
                return httpx.Response(200, json={"task_id": body["content"][0]["text"]})
        elif path.startswith("/v2/query/video_generation/"):
            task_id = path.rsplit("/", 1)[1]
            if task_id == "video-error":
                return httpx.Response(200, json={"status": "failed"})
            return httpx.Response(200, json={"status": "succeeded", "content": {"url": f"https://cdn.example/{task_id}.mp4"}})
        elif path == "/v1/query/video_generation":
            return httpx.Response(200, json={"status": "Success", "file_id": request.url.params["task_id"]})
        elif path == "/v1/files/retrieve":
            return httpx.Response(200, json={"file": {"download_url": f"https://cdn.example/{request.url.params['file_id']}.mp4"}})
        elif request.url.host == "cdn.example":
            return httpx.Response(200, content=MP3 if path.endswith(".mp3") else path.encode())
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    def event(self, cid, command=""):
        from astrbot.core.platform import AstrBotMessage, MessageMember, MessageType

        msg = AstrBotMessage()
        msg.sender = MessageMember("fixture", "fixture")
        msg.type = MessageType.FRIEND_MESSAGE
        msg.session_id = f"webchat!fixture!{cid}"
        msg.message_id = f"req-{cid}"
        msg.message_str = command
        msg.message = []
        return self.adapter.create_event(msg)

    def agent(self, event, *, send=True):
        from astrbot.core.agent_input import collect_plugin_capabilities
        from astrbot.core.astr_agent_context import AgentContextWrapper, AstrAgentContext

        tools, _ = collect_plugin_capabilities(self.context, event)
        return AgentContextWrapper(context=AstrAgentContext(context=self.context, event=event, send_to_user=send), tools=tools)

    async def mark(self, run, args, name="mmx_generate_video"):
        from astrbot.core.astr_agent_runtime.hooks import MainAgentHooks

        tool = run.tools.get_tool(name)
        await MainAgentHooks().on_tool_start(run, tool, args)
        return tool

    async def execute(self, run, tool, args):
        results = [r async for r in self.executor.execute(tool, run, **args)]
        self.assertEqual(1, len(results))
        return results[0].content[0].text

    async def check_permissions(self):
        from astrbot.api import FunctionTool
        from astrbot.core import sp
        from astrbot.core.resource_settings import SETTINGS_SCOPE, tool_ref
        from astrbot.core.star.star import StarMetadata, star_map

        foreign = StarMetadata(author="example", name="other")
        self.enterContext(patch.dict(star_map, {"other.main": foreign}))
        other = FunctionTool(name=self.original.name, description="other", parameters={}, handler_module_path="other.main")
        self.manager.func_list.append(other)
        run = self.agent(self.event("permissions"))
        for tool in run.tools:
            await self.plugin.mark_background_media(run.context.event, tool, {})
        names = {
            "mmx_generate_image", "mmx_generate_music", "mmx_generate_sound_effect",
            "mmx_generate_video", "mmx_video_task_wait",
        }
        self.assertEqual(names, {t.name for t in self.plugin._tools if t.is_background_task})
        self.assertEqual(
            {(self.owner.plugin_id, n) for n in names},
            {(tool_ref(t).source_id, t.name) for t in run.tools if t.is_background_task},
        )
        guarded = next(t for t in run.tools if tool_ref(t) == tool_ref(self.original))
        self.assertIsNot(self.original, guarded)
        await sp.put_async(SETTINGS_SCOPE, "global", tool_ref(guarded).key, {"permission": "admin"})
        try:
            args = {"prompt": "denied", "noWait": True}
            await self.plugin.mark_background_media(run.context.event, guarded, args)
            self.assertIn("Permission denied", await self.execute(run, guarded, args))
            args.pop("noWait")
            await self.plugin.mark_background_media(run.context.event, guarded, args)
            self.assertIn("Background task submitted", await self.execute(run, guarded, args))
            await self.register.call_args.args[1]
            self.assertIn("Permission denied", self.wake.await_args.kwargs["tool_result"][1].content[0].text)
            self.assertEqual([], self.requests)
        finally:
            await sp.put_async(SETTINGS_SCOPE, "global", tool_ref(guarded).key, {"permission": "member"})

    async def check_interleaved_tools(self):
        a, b = (self.agent(self.event(cid)) for cid in ("a", "b"))
        self.assertIsNot(a.tools.get_tool(self.original.name), b.tools.get_tool(self.original.name))
        await self.plugin.mark_background_media(a.context.event, self.original, {"noWait": True})
        self.assertTrue(self.original.is_background_task)
        for i, (direct, background) in enumerate(((a, b), (b, a))):
            self.requests.clear()
            direct_args = {"prompt": "submit", "noWait": True}
            wait_args = {"prompt": "complete"}
            if i == 0:
                wait_args.update(subjectImage="https://cdn.example/subject.png", noWait=False)
                direct_tool = await self.mark(direct, direct_args)
                background_tool = await self.mark(background, wait_args)
            else:
                background_tool = await self.mark(background, wait_args)
                direct_tool = await self.mark(direct, direct_args)
            self.entered = asyncio.Queue()
            self.release.clear()
            ack = await self.execute(background, background_tool, wait_args)
            self.assertRegex(ack, r"Background task submitted\. task_id=[0-9a-f]{32}$")
            self.assertFalse(self.requests)
            task = self.register.call_args.args[1]
            waiter = asyncio.create_task(self.execute(direct, direct_tool, direct_args))
            async with asyncio.timeout(5):
                await self.entered.get()
                await self.entered.get()
                self.assertFalse(waiter.done())
                self.release.set()
                submitted = json.loads(await waiter)
                await task
            self.assertEqual(("submit", "MiniMax-H3-Lite"), (submitted["task_id"], submitted["model"]))
            self.assertTrue(self.original.is_background_task)
            wake = self.wake.await_args.kwargs
            self.assertEqual(background.context.event.unified_msg_origin, wake["umo"])
            self.assertEqual(ack.split("=")[1], wake["source_id"])
            result = json.loads(wake["tool_result"][1].content[0].text)
            self.assertEqual(b"/complete.mp4", Path(result["file_path"]).read_bytes())
            posts = [r for r in self.requests if r.method == "POST"]
            gets = [r.url.path for r in self.requests if r.method == "GET"]
            if i == 0:
                expected_posts = ["/v2/video_generation", "/v1/video_generation"]
                expected_gets = ["/v1/query/video_generation", "/v1/files/retrieve", "/complete.mp4"]
                legacy = next(r for r in posts if r.url.path.startswith("/v1"))
                self.assertNotIn("model", json.loads(legacy.content))
            else:
                expected_posts = ["/v2/video_generation"] * 2
                expected_gets = ["/v2/query/video_generation/complete", "/complete.mp4"]
            self.assertCountEqual(expected_posts, [r.url.path for r in posts])
            self.assertEqual(expected_gets, gets)
        caller = self.agent(self.event("caller"), send=False)
        args = {"prompt": "caller"}
        result = json.loads(await self.execute(caller, await self.mark(caller, args), args))
        self.assertEqual(b"/caller.mp4", Path(result["file_path"]).read_bytes())
        self.assertEqual((2, 2), (self.register.call_count, self.wake.await_count))

        self.requests.clear()
        invalid = {"prompt": "bad", "noWait": "false"}
        ack = await self.execute(a, await self.mark(a, invalid), invalid)
        self.assertIn("Background task submitted", ack)
        await self.register.call_args.args[1]
        error = json.loads(self.wake.await_args.kwargs["tool_result"][1].content[0].text)
        self.assertIn("noWait 必须为布尔值", error["error"])
        self.assertEqual([], self.requests)

    async def check_music_and_agent_cancellation(self):
        run = self.agent(self.event("music"))
        args = {"prompt": "music"}
        ack = await self.execute(run, await self.mark(run, args, "mmx_generate_music"), args)
        self.assertIn("Background task submitted", ack)
        await self.register.call_args.args[1]
        result = json.loads(self.wake.await_args.kwargs["tool_result"][1].content[0].text)
        self.assertEqual(MP3, Path(result["file_path"]).read_bytes())

        self.pause_prefix = "/v2/query/"
        self.release.clear()
        for action in ("stop", "unload"):
            run = self.agent(self.event(action))
            self.entered = asyncio.Queue()
            self.requests.clear()
            args = {"prompt": action}
            await self.execute(run, await self.mark(run, args), args)
            task = self.register.call_args.args[1]
            async with asyncio.timeout(5):
                self.assertEqual("/v2/video_generation", await self.entered.get())
                self.assertEqual(f"/v2/query/video_generation/{action}", await self.entered.get())
                if action == "stop":
                    self.registry.request_agent_stop_all(run.context.event.unified_msg_origin)
                else:
                    await self.plugin.terminate()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(["POST", "GET"], [r.method for r in self.requests])
        self.assertEqual(1, self.wake.await_count)

    async def command(self, kind, event):
        from astrbot.core.platform.astr_message_event import event_context

        with event_context(event):
            return [r async for r in getattr(self.plugin, f"mmx_{kind}")(event)]

    async def check_command_delivery(self):
        from astrbot.core.message.components import Image
        from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr as queues

        outside = Path(os.environ["ASTRBOT_ROOT"], "outside.png")
        outside.write_bytes(b"not an event attachment")
        for kind, args in (
            ("music", "song --format flac"), ("video", "scene --first-frame"),
            ("video", f'scene --first-frame "{outside}"'),
        ):
            reply, = await self.command(kind, self.event("invalid", f"mmx {kind} {args}"))
            self.assertNotIn("后台", reply.chain[0].text)
        self.register.assert_not_called()
        self.assertEqual([], self.requests)

        for kind, prompt, stream, expected in (
            ("music", "song", False, "record"), ("music", "fast-song", True, "record"),
            ("video", "scene", False, "file"), ("video", "fast", True, "file"),
            ("music", "error", False, "plain"), ("video", "video-error", False, "plain"),
        ):
            with self.subTest(kind=kind, prompt=prompt):
                event = self.event(prompt, f"mmx {kind} {prompt}")
                if prompt == "scene":
                    frame = Path(os.environ["ASTRBOT_ROOT"], "attachment.png")
                    frame.write_bytes(b"frame")
                    event.track_temporary_local_file(str(frame))
                    event.message_str += " --subject-image"
                    event.message_obj.message = [Image.fromFileSystem(str(frame))]
                request_id = event.message_obj.message_id
                original_queue = queues.get_or_create_back_queue(request_id, prompt)
                self.requests.clear()
                self.release.clear()
                replies = await self.command(kind, event)
                self.assertEqual(1, len(replies))
                self.assertIn("后台", replies[0].chain[0].text)
                self.assertFalse(event._execution_active)
                await event.send(replies[0])
                await event.send(None)
                self.assertEqual(["plain", "end"], [original_queue.get_nowait()["type"] for _ in range(2)])
                queues.remove_back_queue(request_id)
                if stream:
                    queue = queues.get_or_create_back_queue("next-turn", prompt)
                if prompt == "scene":
                    self.assertFalse(frame.exists())
                self.release.set()
                await self.register.call_args.args[1]
                self.assertEqual(1, sum(r.method == "POST" for r in self.requests))
                if stream:
                    item = queue.get_nowait()
                    self.assertEqual(expected, item["type"])
                    filename = item["data"].split("]", 1)[1].split("|", 1)[0]
                    expected_bytes = MP3 if kind == "music" else b"/fast.mp4"
                    self.assertEqual(expected_bytes, (self.adapter.attachments_dir / filename).read_bytes())
                    self.assertEqual("complete", queue.get_nowait()["type"])
                    self.assertTrue(queue.empty())
                    queues.remove_back_queue("next-turn")
                else:
                    history = await self.db.get_platform_message_history("webchat", prompt)
                    self.assertEqual(1, len(history))
                    part, = history[0].content["message"]
                    self.assertEqual(expected, part["type"])
                    if expected == "plain":
                        self.assertIn("fixture-error" if kind == "music" else "video-error", part["text"])
                    else:
                        attachment = await self.db.get_attachment_by_id(part["attachment_id"])
                        self.assertEqual(MP3 if kind == "music" else b"/scene.mp4", Path(attachment.path).read_bytes())
        for flag in ("--async", "--no-wait"):
            self.requests.clear()
            replies = await self.command("video", self.event(flag, f"mmx video remote {flag}"))
            self.assertIn("task_id=remote，model=MiniMax-H3-Lite", replies[0].chain[0].text)
            self.assertEqual(["/v2/video_generation"], [r.url.path for r in self.requests])
        self.assertEqual(6, self.register.call_count)
        self.wake.assert_not_awaited()

    async def check_reply_only_platform(self):
        from astrbot.api.event import AstrMessageEvent
        from astrbot.core.message.components import Video
        from astrbot.core.platform import PlatformMetadata

        meta = PlatformMetadata(name="fixture", description="fixture", id="fixture", support_proactive_message=False)
        event = AstrMessageEvent("mmx video reply", self.event("reply").message_obj, meta, "reply")
        event.send = AsyncMock()
        send = self.enterContext(patch.object(self.context, "send_message", wraps=self.context.send_message))
        replies = await self.command("video", event)
        self.assertEqual(1, len(replies))
        await self.register.call_args.args[1]
        send.assert_not_called()
        event.send.assert_awaited_once()
        video, = event.send.await_args.args[0].chain
        self.assertIsInstance(video, Video)
        self.assertEqual(b"/reply.mp4", Path(video.file).read_bytes())
        self.assertEqual(1, sum(r.method == "POST" for r in self.requests))

    async def check_stop_and_unload(self):
        self.release.clear()
        stopped = self.event("stopped", "mmx music stopped")
        self.registry.get_background_stop_signal(stopped).set()
        self.assertEqual([], await self.command("music", stopped))
        self.register.assert_not_called()
        for label in ("before", "running"):
            event = self.event(label, "mmx music song")
            await self.command("music", event)
            task = self.register.call_args.args[1]
            if label == "running":
                await asyncio.wait_for(self.entered.get(), 5)
            self.assertEqual(1, self.registry.request_agent_stop_all(event.unified_msg_origin))
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual([], await self.db.get_platform_message_history("webchat", label))
        self.assertEqual(1, len(self.requests))
        active = self.event("active", "mmx video active")
        await self.command("video", active)
        active_task = self.register.call_args.args[1]
        await asyncio.wait_for(self.entered.get(), 5)
        await self.command("music", self.event("queued", "mmx music queued"))
        queued_task = self.register.call_args.args[1]
        await self.plugin.terminate()
        self.assertTrue(active_task.cancelled())
        self.assertTrue(queued_task.cancelled())
        self.assertEqual(2, len(self.requests))
        for cid in ("active", "queued"):
            self.assertEqual([], await self.db.get_platform_message_history("webchat", cid))
        self.wake.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
