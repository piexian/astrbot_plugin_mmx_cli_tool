"""MiniMax 视频生成 API。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..client import MiniMaxClient
from ..endpoints import (
    file_retrieve_endpoint,
    video_gen_endpoint,
    video_gen_v2_endpoint,
    video_task_endpoint,
    video_task_v2_endpoint,
)
from ..video_business import (
    H3VideoModel,
    h3_video_model,
    validate_reference_media,
    validate_video_mode,
)


class VideoAPI:
    """MiniMax 视频生成接口，支持异步提交和轮询。"""

    def __init__(
        self,
        client: MiniMaxClient,
        *,
        default_model: str = "",
        default_sef_model: str = "",
        default_subject_model: str = "",
    ) -> None:
        self._client = client
        self._default_model = default_model
        self._default_sef_model = default_sef_model
        self._default_subject_model = default_subject_model

    def resolve_generation_model(
        self, model: str | None, first_frame: str | None, last_frame: str | None,
        subject: str | list[dict[str, Any]] | None,
    ) -> tuple[str, H3VideoModel | None]:
        """按输入选择默认模型，并在解析媒体前检查区域和模式。"""
        if not model:
            if first_frame and last_frame:
                model = self._default_sef_model
            elif subject:
                model = self._default_subject_model
            else:
                model = self._default_model
        h3 = h3_video_model(model, self._client.open_platform_region)
        validate_video_mode(first_frame, last_frame, subject, model, h3=h3 is not None)
        return model, h3

    async def generate(
        self,
        prompt: str,
        *,
        model: str | None = None,
        first_frame_image: str | None = None,
        last_frame_image: str | None = None,
        subject_reference: list[dict[str, Any]] | None = None,
        callback_url: str | None = None,
        # V2 (MiniMax-H3) 参数
        reference_images: list[str] | None = None,
        reference_videos: list[str] | None = None,
        reference_audios: list[str] | None = None,
        duration: int | None = None,
        ratio: str | None = None,
        resolution: str | None = None,
    ) -> dict[str, Any]:
        """提交视频生成任务，H3 系列走 V2，其余视频模型走 V1。"""
        validate_reference_media(reference_images, reference_videos, reference_audios)
        model, h3 = self.resolve_generation_model(
            model, first_frame_image, last_frame_image, subject_reference
        )
        if h3 is not None:
            return await self._generate_v2(
                prompt=prompt,
                model=model,
                capabilities=h3,
                resolution=resolution,
                first_frame_image=first_frame_image,
                last_frame_image=last_frame_image,
                reference_images=reference_images,
                reference_videos=reference_videos,
                reference_audios=reference_audios,
                duration=duration,
                ratio=ratio,
                callback_url=callback_url,
            )

        v2_options = (duration, ratio, resolution, reference_images, reference_videos, reference_audios)
        if any(value is not None for value in v2_options):
            raise ValueError("参考媒体、duration、ratio 和 resolution 仅支持 H3 视频模型")

        # V1 legacy
        body: dict[str, Any] = {
            "prompt": prompt,
        }
        if model:
            body["model"] = model
        if first_frame_image:
            body["first_frame_image"] = first_frame_image
        if last_frame_image:
            body["last_frame_image"] = last_frame_image
        if subject_reference:
            body["subject_reference"] = subject_reference
        if callback_url:
            body["callback_url"] = callback_url

        return await self._client.request_json(
            "POST",
            video_gen_endpoint(self._client.base_url),
            body=body,
            model=model or "",
        )

    async def _generate_v2(
        self,
        *,
        prompt: str,
        model: str,
        capabilities: H3VideoModel,
        resolution: str | None,
        first_frame_image: str | None = None,
        last_frame_image: str | None = None,
        reference_images: list[str] | None = None,
        reference_videos: list[str] | None = None,
        reference_audios: list[str] | None = None,
        duration: int | None = None,
        ratio: str | None = None,
        callback_url: str | None = None,
    ) -> dict[str, Any]:
        """构建所选 H3 模型的多模态请求。"""
        if not prompt.strip():
            raise ValueError("H3 视频需要非空 prompt")
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]

        # 首帧/尾帧图片
        if first_frame_image:
            content.append({
                "type": "image_url",
                "image_url": {"url": first_frame_image},
                "role": "first_frame",
            })
        if last_frame_image:
            content.append({
                "type": "image_url",
                "image_url": {"url": last_frame_image},
                "role": "last_frame",
            })
        # 参考图片
        for url in reference_images or []:
            content.append({
                "type": "image_url",
                "image_url": {"url": url},
                "role": "reference_image",
            })
        # 参考视频
        for url in reference_videos or []:
            content.append({
                "type": "video_url",
                "video_url": {"url": url},
                "role": "reference_video",
            })
        # 参考音频
        for url in reference_audios or []:
            content.append({
                "type": "audio_url",
                "audio_url": {"url": url},
                "role": "reference_audio",
            })

        if reference_audios and not (reference_images or reference_videos):
            raise ValueError("H3 referenceAudios 需配合至少一个参考图或参考视频")
        body = {
            "model": model,
            "content": content,
            **capabilities.parameters(
                model, resolution=resolution, duration=duration, ratio=ratio,
                has_frame=bool(first_frame_image or last_frame_image),
                has_reference=bool(reference_images or reference_videos or reference_audios),
            ),
        }
        if callback_url:
            body["callback_url"] = callback_url

        return await self._client.request_json(
            "POST",
            video_gen_v2_endpoint(self._client.base_url),
            body=body,
            model=model,
        )

    async def get_task(
        self, task_id: str, *, model: str | None = None
    ) -> dict[str, Any]:
        """按生成模型查询任务，并在 H3 成功时返回 video_url。"""
        if model is None:
            model = self._default_model
        if h3_video_model(model, self._client.open_platform_region) is not None:
            result = await self._client.request_json(
                "GET",
                video_task_v2_endpoint(self._client.base_url, task_id),
                model=model,
            )
            task = result.get("task", result)
            content = task.get("content")
            if (
                task.get("status") == "succeeded"
                and isinstance(content, dict)
                and content.get("url")
            ):
                task["video_url"] = content["url"]
            return task
        return await self._client.request_json(
            "GET",
            video_task_endpoint(self._client.base_url, task_id),
            model=model or "",
        )

    async def wait_for_completion(
        self,
        task_id: str,
        *,
        poll_interval: int = 5,
        timeout: int = 600,
        model: str | None = None,
    ) -> dict[str, Any]:
        """轮询等待视频生成完成。"""
        deadline = asyncio.get_event_loop().time() + timeout

        while asyncio.get_event_loop().time() < deadline:
            result = await self.get_task(task_id, model=model)
            status = result.get("status", "Unknown")
            if status in ("Success", "succeeded"):
                return result
            if status in ("Failed", "failed", "cancelled", "expired"):
                raise RuntimeError(f"视频生成失败: task_id={task_id} ({status})")
            await asyncio.sleep(poll_interval)

        raise TimeoutError(f"视频生成超时 ({timeout}s): task_id={task_id}")

    async def download(
        self, file_id: str, out_path: str, *, video_url: str | None = None
    ) -> str:
        """下载视频到本地。V2 任务传 video_url 直接下载，V1 走 file_retrieve。"""
        if not video_url:
            if not file_id:
                raise ValueError("下载视频需要 file_id 或 video_url")
            res = await self._client.request(
                "GET",
                file_retrieve_endpoint(self._client.base_url, file_id),
            )
            data: dict[str, Any] = res.json()
            video_url = data.get("file", {}).get("download_url", "")
        if not video_url:
            raise RuntimeError(f"未找到下载链接: file_id={file_id}")

        async with httpx.AsyncClient() as cl:
            r = await cl.get(video_url)
            r.raise_for_status()
            from pathlib import Path

            await asyncio.to_thread(Path(out_path).write_bytes, r.content)
        return out_path
