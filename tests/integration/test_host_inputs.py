"""宿主目录、附件和工作台额度窗口。"""

from pathlib import Path
from unittest.mock import patch

from tests.integration.host import HostCase
from astrbot.core.message.components import File, Record, Reply
from astrbot_plugin_mmx_cli_tool.mmx.attachment_input import extract_first_audio_input
from astrbot_plugin_mmx_cli_tool.mmx.utils import get_shared_temp_dir
from astrbot_plugin_mmx_cli_tool.mmx.web_api import MCodeWebAPI


class HostInputTests(HostCase):
    def test_shared_temp_dir_exists(self):
        temp_dir = Path(get_shared_temp_dir())
        self.assertEqual(temp_dir, self.root / "data/temp")
        self.assertTrue(temp_dir.is_dir())
        with patch("astrbot.core.utils.astrbot_path.get_astrbot_temp_path", side_effect=OSError("bad root")):
            with self.assertRaisesRegex(OSError, "bad root"):
                get_shared_temp_dir()

    def test_h3_quota_label_uses_the_matching_window(self):
        windows = {
            "current_interval_total_count": 100, "current_interval_usage_count": 80,
            "current_interval_remaining_percent": 80, "current_weekly_total_count": 1000,
            "current_weekly_usage_count": 800, "current_weekly_remaining_percent": 80,
            "start_time": 0, "end_time": 43200000, "remains_time": 59999,
        }
        for name, expected in (
            ("MiniMax-H3-Max", (True, "周额度", 800)),
            ("MiniMax-H3-Image", (False, "12小时额度", 80)),
        ):
            row = MCodeWebAPI._format_model_remain(dict(windows, model_name=name))
            self.assertEqual(expected, (row["is_video"], row["window_label"], row["remaining"]))


class AudioAttachmentTests(HostCase):
    async def asyncSetUp(self):
        self.audio = self.root / "audio.mp3"
        self.audio.write_bytes(b"audio")

    async def resolve(self, component, *, prefer_url=True):
        return await extract_first_audio_input(
            [component], record_type=Record, file_type=File, reply_type=Reply,
            prefer_url=prefer_url,
        )

    async def test_public_fields_do_not_start_an_attachment_download(self):
        url = "https://cdn.example.test/audio.mp3"
        for component, expected in (
            (File(name="audio.mp3", file=str(self.audio)), str(self.audio)),
            (File(name="audio.mp3", url=url), url),
        ):
            with self.subTest(component=component), patch.object(File, "get_file") as getter:
                self.assertEqual((expected, True), await self.resolve(component))
                getter.assert_not_awaited()
        self.assertEqual((url, True), await self.resolve(Record(file=url)))

    async def test_getter_is_only_called_with_url_return_enabled(self):
        for prefer_url in (True, False):
            component = File(name="audio.mp3")
            with self.subTest(prefer_url=prefer_url), patch.object(
                File, "get_file", side_effect=TypeError("attachment unavailable")
            ) as getter:
                self.assertEqual((None, True), await self.resolve(component, prefer_url=prefer_url))
                getter.assert_awaited_once_with(allow_return_url=True)
