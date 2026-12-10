"""用真实 AstrBot 工具管理器验证后台标志和权限包装。"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class NativeBackgroundTests(unittest.IsolatedAsyncioTestCase):
    def test_guarded_media_tools(self):
        checkout = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            env = {
                **os.environ,
                "ASTRBOT_ROOT": root,
                "ASTRBOT_RELOAD": "0",
                "HOME": root,
                "USERPROFILE": root,
                "PYTHONPATH": os.pathsep.join(
                    [str(checkout.parent), *(os.path.abspath(p) for p in sys.path)]
                ),
            }
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(Path(__file__).resolve()),
                    "NativeBackgroundTests.check_permissions",
                ],
                cwd=root,
                env=env,
                check=True,
            )

    async def check_permissions(self):
        from astrbot.api import FunctionTool
        from astrbot.api.star import Context
        from astrbot.core import db_helper, sp
        from astrbot.core.provider.func_tool_manager import FunctionToolManager
        from astrbot.core.resource_settings import SETTINGS_SCOPE, tool_ref
        from astrbot.core.star.star import StarMetadata, star_map
        from astrbot.core.star.star_handler import EventType, star_handlers_registry
        from astrbot_plugin_mmx_cli_tool.main import Main

        manager = FunctionToolManager()

        class ToolContext:
            add_llm_tools = Context.add_llm_tools
            provider_manager = SimpleNamespace(
                llm_tools=manager, provider_insts=[], inst_map={}
            )

        plugin = Main(ToolContext(), {})
        self.addAsyncCleanup(plugin.terminate)
        self.assertTrue(
            plugin._plugin_data_dir.is_relative_to(Path(os.environ["ASTRBOT_ROOT"]))
        )
        original = manager.get_func("mmx_generate_image")
        owner = StarMetadata(author="piexian", name="astrbot_plugin_mmx_cli_tool")
        foreign = StarMetadata(author="example", name="other")
        self.enterContext(
            patch.dict(
                star_map, {original.handler_module_path: owner, "other.main": foreign}
            )
        )
        manager.func_list.append(
            FunctionTool(
                name=original.name,
                description="other",
                parameters={},
                handler_module_path="other.main",
            )
        )
        selected = manager.get_registered_tools()
        self.assertEqual(19, len(selected))
        hooks = star_handlers_registry.get_handlers_by_event_type(
            EventType.OnUsingLLMToolEvent, only_activated=False
        )
        media_hook = next(
            h.handler for h in hooks if h.handler is Main.mark_background_media
        )
        for tool in selected:
            await media_hook(plugin, None, tool, {})
        expected = {
            "mmx_generate_image",
            "mmx_generate_music",
            "mmx_generate_sound_effect",
            "mmx_video_task_wait",
        }
        self.assertEqual(
            expected, {t.name for t in plugin._tools if t.is_background_task}
        )
        self.assertEqual(
            {(owner.plugin_id, n) for n in expected},
            {(tool_ref(t).source_id, t.name) for t in selected if t.is_background_task},
        )
        guarded = next(t for t in selected if tool_ref(t) == tool_ref(original))
        self.assertIsNot(original, guarded)
        await db_helper.initialize()
        self.addAsyncCleanup(db_helper.engine.dispose)
        self.addAsyncCleanup(sp.close)
        await sp.put_async(
            SETTINGS_SCOPE, "global", tool_ref(guarded).key, {"permission": "admin"}
        )
        self.assertIn("Permission denied", await guarded.call(None, prompt=""))


if __name__ == "__main__":
    unittest.main()
