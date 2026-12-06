"""MiniMax 视频生成 FunctionTool。"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import FunctionTool, logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from ..mmx.apis.video import VideoAPI
from ..mmx.utils import resolve_image
from ..mmx.video_business import VideoInputError, validate_reference_media
from .schema import array_param, boolean_param, integer_param, object_parameters, string_param
from .result import tool_result


def _hint_json(error: str, hint: str, example: dict | None = None) -> str:
    """构造带提示的错误 JSON。"""
    resp: dict = {"ok": False, "error": error, "hint": hint}
    if example:
        resp["example"] = example
    resp["docs"] = "https://platform.minimaxi.com/docs/api-reference/video-generation"
    return json.dumps(resp, ensure_ascii=False)


@dataclass
class GenerateVideoTool(FunctionTool):
    """LLM 工具：调用 MiniMax 视频生成 API。

    支持 T2V、I2V、SEF（首尾帧插值）、S2V（角色一致性）四种模式。
    """

    def __init__(
        self,
        api: VideoAPI,
        poll_interval: int = 5,
        video_timeout: int = 600,
        data_dir: str = ".",
        cache_dir: str | None = None,
        extra_allowed_dirs: list[str] | None = None,
    ):
        super().__init__(
            name="mmx_generate_video",
            description=(
                "Generate a video using MiniMax AI.\n"
                "Modes:\n"
                "  T2V: text prompt only\n"
                "  I2V: firstFrame image\n"
                "  SEF: firstFrame + lastFrame (start-end frame interpolation)\n"
                "  S2V: subjectImage (character consistency)\n"
                "  H3 video models: text, first/last frame, or reference media; duration, resolution and ratio.\n"
                "Model selection follows plugin configuration unless explicitly set."
            ),
            parameters=object_parameters(
                {
                    "prompt": string_param("Video description (required)"),
                    "model": string_param(
                        "Model override. Omit to use plugin default_video_model or the configured SEF/S2V model. "
                        "H3 video models use V2; available variants depend on the open platform region."
                    ),
                    "firstFrame": string_param(
                        "First frame image (URL, plugin-data path, or AstrBot temp path)."
                    ),
                    "lastFrame": string_param(
                        "Last frame image. H3 accepts a last frame alone; V1 also requires firstFrame."
                    ),
                    "subjectImage": string_param(
                        "Subject reference image for character consistency (URL, plugin-data path, or AstrBot temp path)."
                    ),
                    "callbackUrl": string_param(
                        "Webhook URL for completion notification"
                    ),
                    "noWait": boolean_param(
                        "Return task_id immediately without waiting for completion."
                    ),
                    "pollInterval": integer_param(
                        "Polling interval in seconds when waiting."
                    ),
                    # V2 (MiniMax-H3) 参数
                    "duration": integer_param(
                        "H3 duration in whole seconds: 5-15 for Max/Max-Turbo, otherwise 4-15."
                    ),
                    "resolution": string_param(
                        "H3 output resolution: 480P, 768P or 2K, depending on the model and region."
                    ),
                    "ratio": string_param(
                        "H3 aspect ratio: adaptive, 21:9, 16:9, 4:3, 1:1, 3:4, 9:16. Frames use adaptive; "
                        "text and Lite/NC reference media need a concrete ratio."
                    ),
                    "referenceImages": array_param(
                        "Reference images for MiniMax-H3 (URL, plugin-data path, or AstrBot temp path). Up to 9.",
                        string_param("Image URL or local path."),
                    ),
                    "referenceVideos": array_param(
                        "Reference videos for MiniMax-H3 (URL or mm_file:// ID). Up to 3.",
                        string_param("Video URL or mm_file:// ID."),
                    ),
                    "referenceAudios": array_param(
                        "Reference audios for MiniMax-H3 (URL or mm_file:// ID). Up to 3. Requires a reference image or video.",
                        string_param("Audio URL or mm_file:// ID."),
                    ),
                },
                required=["prompt"],
            ),
        )
        self._api = api
        self._poll_interval = poll_interval
        self._video_timeout = video_timeout
        self._data_dir = data_dir
        self._cache_dir = cache_dir or data_dir
        self._extra_allowed_dirs = extra_allowed_dirs

    async def _resolve_image(self, value: str) -> str:
        return await resolve_image(
            value, data_dir=self._data_dir, extra_allowed_dirs=self._extra_allowed_dirs
        )

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        prompt = kwargs.get("prompt", "")
        if not prompt:
            return tool_result(
                _hint_json(
                    "缺少 prompt 参数",
                    "prompt 为必需参数，请描述你想要生成的视频内容",
                    {"prompt": "A cat playing piano, cinematic lighting"},
                )
            )

        first_frame = kwargs.get("firstFrame")
        last_frame = kwargs.get("lastFrame")
        subject_image = kwargs.get("subjectImage")
        model = kwargs.get("model")
        callback_url = kwargs.get("callbackUrl")
        no_wait = kwargs.get("noWait", False)
        poll_interval = kwargs.get("pollInterval") or self._poll_interval

        try:
            reference_images = kwargs.get("referenceImages")
            reference_videos = kwargs.get("referenceVideos")
            reference_audios = kwargs.get("referenceAudios")
            validate_reference_media(reference_images, reference_videos, reference_audios)
            selected_model, _ = self._api.resolve_generation_model(
                model, first_frame, last_frame, subject_image
            )
            subject_reference = None
            if subject_image:
                image = await self._resolve_image(subject_image)
                subject_reference = [{"type": "character", "image": [image]}]
            if reference_images:
                reference_images = [await self._resolve_image(p) for p in reference_images]
            result = await self._api.generate(
                prompt=prompt,
                model=selected_model,
                first_frame_image=await self._resolve_image(first_frame) if first_frame else None,
                last_frame_image=await self._resolve_image(last_frame) if last_frame else None,
                subject_reference=subject_reference,
                reference_images=reference_images,
                reference_videos=reference_videos,
                reference_audios=reference_audios,
                duration=kwargs.get("duration"),
                ratio=kwargs.get("ratio"),
                resolution=kwargs.get("resolution"),
                callback_url=callback_url,
            )
        except VideoInputError as exc:
            return tool_result(json.dumps(exc.payload, ensure_ascii=False))
        except Exception as e:
            logger.error(f"[mmx] 视频生成失败: {e}")
            return tool_result(
                json.dumps(
                    {"ok": False, "error": f"视频生成失败: {e}"}, ensure_ascii=False
                )
            )

        task_id = result.get("task_id", "")
        status = result.get("status", "Unknown")

        if not task_id:
            return tool_result(_hint_json("未返回视频任务 ID", "请检查任务提交结果"))
        if no_wait:
            return tool_result(
                json.dumps(
                    {
                        "ok": True,
                        "task_id": task_id,
                        "model": selected_model,
                        "status": status,
                        "hint": "使用 mmx_video_task_get 查询进度，model 与生成时相同",
                    },
                    ensure_ascii=False,
                )
            )

        # 同步等待完成
        try:
            final = await self._api.wait_for_completion(
                task_id,
                poll_interval=poll_interval,
                timeout=self._video_timeout,
                model=selected_model,
            )
            file_id = final.get("file_id", "")
            v2_url = final.get("video_url", "")
            if not file_id and not v2_url:
                return tool_result(_hint_json("视频任务未返回可下载文件", f"请查询任务 {task_id}"))
            resp = {
                "ok": True,
                "task_id": task_id,
                "status": final.get("status", "Success"),
                "file_id": file_id,
                "video_url": v2_url,
            }
            # 先下载到 AstrBot 临时目录，失败才回退远程链接/手动下载
            saved = None
            try:
                safe_task_id = (
                    task_id
                    if re.fullmatch(r"[A-Za-z0-9_-]+", str(task_id))
                    else uuid.uuid4().hex
                )
                out_path = Path(self._cache_dir) / f"mmx_video_{safe_task_id}.mp4"
                saved = await self._api.download(
                    file_id, str(out_path), video_url=v2_url or None
                )
            except Exception as e:
                logger.warning(f"[mmx] 视频下载到本地失败，仅返回远程信息: {e}")
            if saved:
                resp["file_path"] = saved
                resp["hint"] = (
                    "视频已保存到本地。发送视频时必须使用 file_path 本地路径，"
                    "不要使用 video_url 远程链接（接收端可能无法下载）。"
                )
            elif v2_url and not file_id:
                resp["hint"] = "视频已完成，下载链接已返回（V2 直链）"
            else:
                resp["hint"] = "使用 mmx_video_download 工具下载视频文件"
            return tool_result(json.dumps(resp, ensure_ascii=False))
        except TimeoutError:
            return tool_result(
                json.dumps(
                    {
                        "ok": True,
                        "task_id": task_id,
                        "model": selected_model,
                        "status": "Processing",
                        "message": f"视频仍在生成中，task_id={task_id}，请稍后查询",
                        "hint": "使用 mmx_video_task_get 工具查询进度",
                    },
                    ensure_ascii=False,
                )
            )
