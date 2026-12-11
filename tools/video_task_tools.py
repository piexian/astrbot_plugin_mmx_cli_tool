"""MiniMax 视频任务查询与下载 FunctionTool。"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import FunctionTool, logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from ..mmx.apis.video import VideoAPI
from ..mmx.utils import is_url, resolve_data_path
from .background import BackgroundMediaTool, MediaOperation
from .result import tool_result
from .schema import integer_param, object_parameters, string_param
from .video_tools import wait_video_result


@dataclass
class QueryVideoTaskTool(FunctionTool):
    """LLM 工具：查询 MiniMax 视频生成任务状态。"""

    def __init__(self, api: VideoAPI):
        super().__init__(
            name="mmx_video_task_get",
            description="Query a video task. Completed H3 tasks return video_url; V1 tasks return file_id.",
            parameters=object_parameters(
                {
                    "taskId": string_param(
                        "Video generation task ID (returned by mmx_generate_video)"
                    ),
                    "model": string_param(
                        "Use the same model as generation; omit to use the configured default_video_model."
                    ),
                },
                required=["taskId"],
            ),
        )
        self._api = api

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        task_id = kwargs.get("taskId", "")
        if not task_id:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "缺少 taskId 参数",
                        "hint": "请提供 mmx_generate_video 返回的 task_id",
                        "example": {"taskId": "task_xxxxxxxxxxxx"},
                    },
                    ensure_ascii=False,
                )
            )

        try:
            result = await self._api.get_task(task_id, model=kwargs.get("model"))
        except Exception as e:
            logger.error(f"[mmx] 视频任务查询失败: {e}")
            return tool_result(
                json.dumps(
                    {"ok": False, "error": f"视频任务查询失败: {e}"},
                    ensure_ascii=False,
                )
            )

        status = str(result.get("status", "Unknown"))
        status_lower = status.lower()
        # V1: file_id + Success/Failed/Processing；V2: content.url + succeeded/failed/cancelled/expired
        file_id = result.get("file_id", "")
        video_url = result.get("video_url", "")
        resp: dict = {"ok": True, "task_id": task_id, "status": status}
        if file_id or video_url:
            if file_id:
                resp["file_id"] = file_id
            if video_url:
                resp["video_url"] = video_url
            resp["hint"] = (
                "视频已完成，使用 mmx_video_download 工具（传 videoUrl）下载到本地后再发送"
                if video_url and not file_id
                else "视频已完成，使用 mmx_video_download 工具下载"
            )
        elif status_lower in ("processing", "queued", "running", "pending"):
            resp["hint"] = "视频仍在生成中，请稍后再次查询"
        elif status_lower in ("failed", "cancelled", "expired"):
            resp["ok"] = False
            resp["error"] = f"视频生成失败（{status}）"
        return tool_result(json.dumps(resp, ensure_ascii=False))


@dataclass
class WaitVideoTaskTool(BackgroundMediaTool):
    """LLM 工具：等待并下载已提交的 MiniMax 视频。"""

    def __init__(
        self, api: VideoAPI, poll_interval: int, timeout: int, cache_dir: str,
        *, operation: MediaOperation,
    ):
        super().__init__(
            operation=operation,
            name="mmx_video_task_wait",
            description=(
                "Wait for an existing MiniMax video task and download the result. "
                "Never submits a new generation. Send the local file_path when available."
            ),
            parameters=object_parameters({
                "taskId": string_param("MiniMax task_id from mmx_generate_video, not the AstrBot background task ID."),
                "model": string_param("Use the model returned at submission, including an empty string for V1. Omit to use default_video_model."),
                "pollInterval": integer_param("Positive polling interval in seconds. Defaults to the plugin setting."),
            }, required=["taskId"]),
        )
        self._api = api
        self._poll_interval = poll_interval
        self._timeout = timeout
        self._cache_dir = cache_dir

    async def _run(self, **kwargs) -> ToolExecResult:
        task_id = kwargs.get("taskId")
        model = kwargs.get("model")
        interval = kwargs.get("pollInterval", self._poll_interval)
        try:
            if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
                raise ValueError("taskId 必须是 mmx_generate_video 返回的 MiniMax 任务 ID")
            if model is not None and not isinstance(model, str):
                raise ValueError("model 必须为字符串")
            if type(interval) is not int or interval <= 0:
                raise ValueError("pollInterval 必须为正整数秒")
            return await wait_video_result(
                self._api, task_id, model=model, poll_interval=interval,
                timeout=self._timeout, cache_dir=self._cache_dir,
            )
        except Exception as exc:
            return tool_result(json.dumps({"ok": False, "task_id": task_id, "error": str(exc)}, ensure_ascii=False))


@dataclass
class DownloadVideoTool(FunctionTool):
    """LLM 工具：下载已完成的 MiniMax 视频。"""

    def __init__(
        self, api: VideoAPI, data_dir: str = ".", cache_dir: str | None = None
    ):
        super().__init__(
            name="mmx_video_download",
            description="Download a completed video by file ID or V2 video URL. Returns the local file path.",
            parameters=object_parameters(
                {
                    "fileId": string_param(
                        "File ID of the completed V1 video (from mmx_video_task_get result)"
                    ),
                    "videoUrl": string_param(
                        "Direct URL of the completed H3 video (from mmx_video_task_get result)"
                    ),
                    "out": string_param(
                        "Output file path under the plugin data directory (optional; saves to the AstrBot temp directory if omitted)"
                    ),
                },
            ),
        )
        self._api = api
        self._data_dir = data_dir
        self._cache_dir = cache_dir or data_dir

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        file_id = str(kwargs.get("fileId") or "").strip()
        video_url = str(kwargs.get("videoUrl") or "").strip()
        if not file_id and not video_url:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "缺少 fileId 或 videoUrl 参数",
                        "hint": "请提供 mmx_video_task_get 返回的 file_id 或 video_url",
                        "example": {"fileId": "file_xxxxxxxxxxxx"},
                    },
                    ensure_ascii=False,
                )
            )
        if video_url and not is_url(video_url):
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "videoUrl 必须为 HTTP(S) URL",
                        "hint": "请提供 mmx_video_task_get 返回的 video_url",
                    },
                    ensure_ascii=False,
                )
            )

        out = str(kwargs.get("out") or "").strip()
        if out:
            out_path = resolve_data_path(self._data_dir, out)
            if out_path is None:
                return tool_result(
                    json.dumps(
                        {
                            "ok": False,
                            "error": "out 路径不合法",
                            "hint": f"out 必须位于插件数据目录内：{self._data_dir}",
                        },
                        ensure_ascii=False,
                    )
                )
        else:
            token = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
            out_path = (Path(self._cache_dir) / f"mmx_video_{token}.mp4").resolve()
        if out_path == Path(self._data_dir).resolve():
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "out 必须是文件路径",
                        "hint": "请提供插件数据目录内的文件路径，例如 videos/output.mp4",
                    },
                    ensure_ascii=False,
                )
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            saved = await self._api.download(
                file_id, str(out_path), video_url=video_url or None
            )
        except Exception as e:
            logger.error(f"[mmx] 视频下载失败: {e}")
            return tool_result(
                json.dumps(
                    {"ok": False, "error": f"视频下载失败: {e}"},
                    ensure_ascii=False,
                )
            )

        return tool_result(
            json.dumps(
                {"ok": True, "file_path": saved, "message": "视频下载完成"},
                ensure_ascii=False,
            )
        )
