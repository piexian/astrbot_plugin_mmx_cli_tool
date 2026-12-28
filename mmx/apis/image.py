"""MiniMax 图片生成：Matrix 文生图、开放平台 H3 生成与编辑及 image-01。"""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from types import EllipsisType
from typing import Any, Literal

import httpx

from ..client import MiniMaxClient
from ..endpoints import h3_image_edits_endpoint, h3_image_generations_endpoint, image_endpoint
from ..errors import ErrorCategory, MiniMaxError
from ..image_inputs import (
    ImageInputError,
    h3_edit_images,
    h3_size_options,
    reference_list,
    subject_image_field,
)
from ..matrix import MatrixAPI
from ..utils import parse_subject_ref, resolve_image, resolve_subject_reference


_H3_MODELS = {"MiniMax-H3-Image", "MiniMax-H3-Image-Highspeed"}


def _h3_image_suffix(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("H3 返回的图片不是可识别的 JPEG、PNG 或 WebP")


def _validate_count(n: int, maximum: int) -> None:
    if type(n) is not int or not 1 <= n <= maximum:
        raise ImageInputError(f"n 必须为 1-{maximum} 的整数")


class ImageAPI:
    """MiniMax 图片生成接口（Matrix 优先，开放平台回退）。"""

    def __init__(
        self,
        client: MiniMaxClient,
        matrix: MatrixAPI | None = None,
        matrix_login: Callable[[], AbstractAsyncContextManager[bool]] | None = None,
        default_model: str = "",
        *,
        data_dir: str | None = None,
        extra_allowed_dirs: list[str] | None = None,
    ) -> None:
        self._client = client
        self._matrix = matrix
        self._matrix_login = matrix_login
        # 开放平台回退默认（配置项 default_image_model）
        self._default_model = default_model
        self._data_dir = data_dir
        self._extra_dirs = extra_allowed_dirs

    async def generate(
        self,
        prompt: str,
        *,
        model: str | None = None,
        n: int = 1,
        aspect_ratio: str | None = None,
        resolution: Literal["1K", "2K", "4K"] | None = None,
        width: int | None = None,
        height: int | None = None,
        size: str | None = None,
        area: Literal["1K", "2K", "4K"] | None = None,
        response_format: Literal["url", "base64"] = "url",
        prompt_optimizer: bool = True,
        aigc_watermark: bool = False,
        subject_reference: list[dict[str, Any]] | None = None,
        subject_ref: str | None = None,
        reference_images: list[str] | EllipsisType = ...,
        seed: int | None = None,
        _before_submit: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """生成图片；路由在提交请求前一次性决定，超时或部分成功不跨路由重试。"""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ImageInputError("prompt 不能为空")
        if model is not None and not isinstance(model, str):
            raise ImageInputError("model 必须为字符串")
        if aspect_ratio is not None and not isinstance(aspect_ratio, str):
            raise ImageInputError("aspect_ratio 必须为字符串")
        if response_format not in ("url", "base64"):
            raise ImageInputError("response_format 只支持 url 或 base64")
        if type(prompt_optimizer) is not bool or type(aigc_watermark) is not bool:
            raise ImageInputError("prompt_optimizer 和 aigc_watermark 必须为布尔值")
        if seed is not None and type(seed) is not int:
            raise ImageInputError("seed 必须为整数")
        if area is not None:
            if resolution is not None:
                raise ImageInputError("area 与 resolution 不能同时使用")
            resolution = area
        if resolution not in (None, "1K", "2K", "4K"):
            raise ImageInputError("area/resolution 只支持 1K、2K 或 4K")
        if (width is None) != (height is None):
            raise ImageInputError("--width 和 --height 必须同时提供")
        if width is not None:
            if type(width) is not int or type(height) is not int:
                raise ImageInputError("width 和 height 必须为整数")
        if size is not None and not isinstance(size, str):
            raise ImageInputError("size 必须为 auto 或 宽x高")

        supplied_refs = (
            subject_ref is not None,
            subject_reference is not None,
            reference_images is not ...,
        )
        if sum(supplied_refs) > 1:
            raise ImageInputError("subject_ref、subject_reference 和 reference_images 不能同时使用")
        if subject_ref is not None and (
            not isinstance(subject_ref, str) or not subject_ref.strip()
        ):
            raise ImageInputError("subject_ref 必须为非空图片引用")
        if subject_reference is not None and (
            not isinstance(subject_reference, list) or not subject_reference
        ):
            raise ImageInputError("subject_reference 必须为非空参考图列表")
        refs = None if reference_images is ... else reference_list(reference_images)
        open_only = (
            bool(model)
            or width is not None
            or height is not None
            or seed is not None
            or subject_reference is not None
            or subject_ref is not None
            or refs is not None
            or size is not None
            or response_format != "url"
            or aigc_watermark
            or not prompt_optimizer
        )
        if not open_only and self._matrix is not None and self._matrix_login is not None:
            async with self._matrix_login() as logged_in:
                if logged_in:
                    _validate_count(n, 9)
                    if _before_submit is not None:
                        _before_submit("matrix")
                    return await self._generate_matrix(
                        prompt, n=n, aspect_ratio=aspect_ratio, resolution=resolution
                    )

        effective_model = model or self._default_model or None
        use_h3 = effective_model in _H3_MODELS
        _validate_count(n, 10 if use_h3 else 9)
        if use_h3:
            if seed is not None:
                raise ImageInputError("seed 仅 image-01 系列模型支持")
            if subject_ref is not None:
                _, image = parse_subject_ref(subject_ref)
                refs = reference_list([image])
            elif subject_reference is not None:
                if len(subject_reference) != 1:
                    raise ImageInputError("H3 的 subject_reference 仅支持单图，多张请用 reference_images")
                item = subject_reference[0]
                key = subject_image_field(item)
                image = item[key]
                if isinstance(image, list) and len(image) == 1:
                    (image,) = image
                refs = reference_list([image])
            return await self._generate_h3(
                prompt,
                model=effective_model,
                n=n,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                width=width,
                height=height,
                size=size,
                reference_images=refs,
                before_submit=_before_submit,
                response_format=response_format,
                prompt_optimizer=prompt_optimizer,
                aigc_watermark=aigc_watermark,
            )
        if refs is not None or size is not None:
            raise ImageInputError("reference_images 和 size 需要显式指定 H3 图片模型或配置默认 H3 图片模型")
        if resolution is not None:
            raise ImageInputError(
                "resolution 需要 MiniMax Code 登录（H3 Image）或默认/指定 H3 模型"
            )
        if width is not None and height is not None:
            if any(not 512 <= side <= 2048 or side % 8 for side in (width, height)):
                raise ImageInputError("image-01 宽高须为 512-2048 且为 8 的倍数")
        if subject_ref is not None:
            subject_reference = await resolve_subject_reference(
                subject_ref, data_dir=self._data_dir, extra_allowed_dirs=self._extra_dirs
            )
        elif subject_reference is not None:
            subject_reference = await self._legacy_subjects(subject_reference)
        if _before_submit is not None:
            _before_submit("open")
        return await self._generate_open(
            prompt,
            model=model,
            n=n,
            aspect_ratio=aspect_ratio,
            width=width,
            height=height,
            response_format=response_format,
            prompt_optimizer=prompt_optimizer,
            aigc_watermark=aigc_watermark,
            subject_reference=subject_reference,
            seed=seed,
        )

    async def _legacy_subjects(self, refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        resolved = []
        for ref in refs:
            key = subject_image_field(ref)
            value = ref[key]
            inputs = value if isinstance(value, list) else [value]
            if not inputs or any(not isinstance(v, str) or not v.strip() for v in inputs):
                raise ImageInputError("subject_reference 的图片引用不能为空")
            images = [
                await resolve_image(
                    v, data_dir=self._data_dir, extra_allowed_dirs=self._extra_dirs
                )
                for v in inputs
            ]
            item = {"type": ref.get("type", "character")}
            item[key] = images if isinstance(value, list) else images[0]
            resolved.append(item)
        return resolved

    async def _generate_matrix(
        self,
        prompt: str,
        *,
        n: int,
        aspect_ratio: str | None,
        resolution: str | None,
    ) -> dict[str, Any]:
        """Matrix 网关生图，响应归一化为 data.image_urls 并保留元数据。"""
        assert self._matrix is not None
        data = await self._matrix.image_synthesize(
            [prompt] * n, aspect_ratio=aspect_ratio, resolution=resolution
        )
        items = data.get("success_items")
        entries = [e for e in items if isinstance(e, dict)] if isinstance(items, list) else []
        urls = [e["output_url"] for e in entries if e.get("output_url")]
        failed = data.get("failed_items")
        failures = [e for e in failed if isinstance(e, dict)] if isinstance(failed, list) else []
        result = {
            "data": {"image_urls": urls, "image_base64": []},
            "meta": {
                "route": "matrix",
                "total_requested": data.get("total_requested", n),
                "total_success": data.get("total_success", len(urls)),
                "failed_items": failures,
            },
        }
        if urls:
            return result
        reason = next(
            (str(e["error_msg"]) for e in failures if e.get("error_msg")),
            "服务端未返回生成结果",
        )
        raise MiniMaxError(ErrorCategory.GENERAL, f"图片生成失败: {reason}")

    async def _generate_h3(
        self,
        prompt: str,
        *,
        model: str,
        n: int,
        aspect_ratio: str | None,
        resolution: str | None,
        width: int | None,
        height: int | None,
        size: str | None,
        reference_images: list[str] | None,
        before_submit: Callable[[str], None] | None,
        response_format: str,
        prompt_optimizer: bool,
        aigc_watermark: bool,
    ) -> dict[str, Any]:
        """开放平台 H3 文生图或参考图编辑，两者共用响应格式。"""
        if len(prompt.strip()) > 32_000:
            raise ImageInputError("H3 prompt 最长为 32000 个字符（不含首尾空白）")
        if reference_images is not None and not prompt_optimizer:
            raise ImageInputError("H3 编辑不支持关闭提示词优化（prompt_optimizer）")
        dimensions = h3_size_options(
            size, width, height, aspect_ratio, resolution,
            n=n,
            response_format=response_format,
            prompt_optimizer=prompt_optimizer,
        )
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": n,
            "response_format": "b64_json" if response_format == "base64" else "url",
            **dimensions,
        }
        if not prompt_optimizer:
            body["disable_prompt_enhanced"] = True
        if aigc_watermark:
            body["aigc_watermark"] = True
        if reference_images is None:
            endpoint = h3_image_generations_endpoint
        else:
            endpoint = h3_image_edits_endpoint
            body["images"] = await h3_edit_images(
                body, reference_images, self._data_dir, self._extra_dirs
            )
        if before_submit is not None:
            before_submit("open")
        payload = await self._client.request_json(
            "POST",
            endpoint(self._client.base_url),
            body=body,
            model=model,
            timeout=600,
        )
        items = payload.get("data")
        entries = [e for e in items if isinstance(e, dict)] if isinstance(items, list) else []
        urls = [e["url"] for e in entries if e.get("url")]
        b64_images = [e["b64_json"] for e in entries if e.get("b64_json")]
        failures = [
            {
                "code": (e.get("error") or {}).get("code"),
                "error_msg": (e.get("error") or {}).get("message", "生成失败"),
            }
            for e in entries
            if e.get("error")
        ]
        if urls or b64_images:
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            return {
                "data": {"image_urls": urls, "image_base64": b64_images},
                "meta": {
                    "route": "open",
                    "model": model,
                    "total_success": usage.get("generated_images", len(urls) + len(b64_images)),
                    "failed_items": failures,
                    "usage": usage or None,
                    "request_id": payload.get("request_id"),
                },
            }
        reason = next((f["error_msg"] for f in failures if f["error_msg"]), "服务端未返回生成结果")
        raise MiniMaxError(ErrorCategory.GENERAL, f"图片生成失败: {reason}")

    async def _generate_open(
        self,
        prompt: str,
        *,
        model: str | None,
        n: int,
        aspect_ratio: str | None,
        width: int | None,
        height: int | None,
        response_format: str,
        prompt_optimizer: bool,
        aigc_watermark: bool,
        subject_reference: list[dict[str, Any]] | None,
        seed: int | None,
    ) -> dict[str, Any]:
        """开放平台 /v1/image_generation（image-01 系列）。"""
        effective_model = model or self._default_model or None
        body: dict[str, Any] = {
            "prompt": prompt,
            "n": n,
            "response_format": response_format,
            "prompt_optimizer": prompt_optimizer,
        }
        if effective_model:
            body["model"] = effective_model
        if aigc_watermark:
            body["aigc_watermark"] = True
        if aspect_ratio:
            body["aspect_ratio"] = aspect_ratio
        if width and height:
            body["width"] = width
            body["height"] = height
        if subject_reference:
            body["subject_reference"] = subject_reference
        if seed is not None:
            body["seed"] = seed

        result = await self._client.request_json(
            "POST",
            image_endpoint(self._client.base_url),
            body=body,
            model=effective_model or "",
        )
        result["meta"] = {"route": "open"}
        return result
    async def save(
        self,
        response: dict[str, Any],
        out_dir: str = ".",
        prefix: str = "image",
    ) -> list[str]:
        """下载响应中的图片到本地，返回文件路径列表。"""
        data = response.get("data", {})
        urls = data.get("image_urls", [])
        base64_images = data.get("image_base64", [])

        saved: list[str] = []
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)

        token = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"

        is_h3 = (response.get("meta") or {}).get("model") in _H3_MODELS

        async def store_image(content: bytes) -> None:
            suffix = _h3_image_suffix(content) if is_h3 else ".png"
            path = out / f"{prefix}_{token}_{len(saved)}{suffix}"
            await asyncio.to_thread(path.write_bytes, content)
            saved.append(str(path))

        for url in urls:
            async with httpx.AsyncClient() as client:
                res = await client.get(url)
                res.raise_for_status()
                await store_image(res.content)

        for encoded in base64_images:
            await store_image(base64.b64decode(encoded))

        return saved
