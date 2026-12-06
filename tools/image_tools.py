"""MiniMax 图片生成 FunctionTool。"""

from __future__ import annotations

import json
from dataclasses import dataclass

from astrbot.api import FunctionTool, logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from ..mmx.apis.image import ImageAPI
from .result import tool_result
from .schema import array_param, boolean_param, integer_param, object_parameters, string_param


@dataclass
class GenerateImageTool(FunctionTool):
    """LLM 工具：调用 MiniMax 图片生成 API。"""

    def __init__(
        self,
        api: ImageAPI,
        cache_dir: str = ".",
    ):
        super().__init__(
            name="mmx_generate_image",
            description=(
                "Generate images from text, or edit ordered reference images with an open-platform H3 model. "
                "Generated images are downloaded to the local AstrBot temp directory; the result includes "
                "file_paths (local paths) and image_urls (remote URLs). Always send images via the local "
                "file_paths — do not pass the remote image_urls to sending tools."
            ),
            parameters=object_parameters(
                {
                    "prompt": string_param(
                        "Detailed image description in English or Chinese"
                    ),
                    "aspectRatio": string_param(
                        "Aspect ratio, e.g. 16:9. Open H3 also accepts auto; do not combine its explicit dimensions with an aspect ratio."
                    ),
                    "resolution": string_param(
                        "1K, 2K or 4K on Matrix or open H3. Do not combine with explicit dimensions."
                    ),
                    "area": string_param("Alias for resolution; provide only one."),
                    "size": string_param("Open H3: auto or WIDTHxHEIGHT, e.g. 2720x1536. Do not combine with width/height."),
                    "n": integer_param("Image count: open H3 1-10; Matrix and image-01 1-9."),
                    "seed": integer_param(
                        "Random seed for image-01 only."
                    ),
                    "width": integer_param(
                        "Set both width and height. Open H3: 655360-20000000 pixels, ratio 1:3 to 3:1. Image-01: 512-2048, multiple of 8."
                    ),
                    "height": integer_param(
                        "Custom height in pixels; see width for model limits."
                    ),
                    "promptOptimizer": boolean_param(
                        "Default true. H3 edits require true. H3 text-to-image with false needs explicit dimensions or a non-auto aspectRatio."
                    ),
                    "aigcWatermark": boolean_param(
                        "Embed a visible watermark (open-platform route)."
                    ),
                    "responseFormat": string_param(
                        "Response format: url (default) or base64."
                    ),
                    "model": string_param(
                        "Explicit models use the open platform. Omit for Matrix text-to-image when available, otherwise default_image_model. H3 edits require MiniMax-H3-Image or MiniMax-H3-Image-Highspeed, explicitly or as the configured default."
                    ),
                    "subjectRef": string_param(
                        "Image-01 character reference or H3 single-image edit. Accepts an image or type=character,image=...; conflicts with referenceImages."
                    ),
                    "referenceImages": array_param(
                        "H3 edit: 1-16 image references in Picture order. Omit for generation; empty is invalid.",
                        string_param("HTTP(S) URL, image data URI, mm_file:// ID or allowed local image path"),
                    ),
                },
                required=["prompt"],
            ),
        )
        self._api = api
        self._cache_dir = cache_dir

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        prompt = kwargs.get("prompt", "")
        if not prompt:
            return tool_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "缺少 prompt 参数",
                        "hint": "请提供 prompt 参数描述想要生成的图片内容",
                        "example": {"prompt": "A cat in a spacesuit, digital art"},
                    },
                    ensure_ascii=False,
                )
            )

        try:
            unknown = kwargs.keys() - self.parameters["properties"].keys()
            if unknown:
                raise ValueError(f"不支持的图片参数: {', '.join(sorted(unknown))}")
            result = await self._api.generate(
                prompt=prompt,
                model=kwargs.get("model"),
                n=kwargs.get("n", 1),
                aspect_ratio=kwargs.get("aspectRatio"),
                area=kwargs.get("area"),
                size=kwargs.get("size"),
                resolution=kwargs.get("resolution"),
                width=kwargs.get("width"),
                height=kwargs.get("height"),
                prompt_optimizer=kwargs.get("promptOptimizer", True),
                aigc_watermark=kwargs.get("aigcWatermark", False),
                response_format=kwargs.get("responseFormat", "url"),
                subject_ref=kwargs.get("subjectRef"),
                reference_images=kwargs.get("referenceImages", ...),
                seed=kwargs.get("seed"),
            )
        except Exception as e:
            logger.error(f"[mmx] 图片生成失败: {e}")
            return tool_result(
                json.dumps(
                    {"ok": False, "error": f"图片生成失败: {e}"}, ensure_ascii=False
                )
            )

        data = result.get("data", {})
        image_urls = data.get("image_urls", [])
        task_id = data.get("task_id", "")

        resp: dict = {
            "ok": True,
            "image_urls": image_urls,
            "task_id": task_id,
            "count": len(image_urls) + len(data.get("image_base64", [])),
        }
        failures = result.get("meta", {}).get("failed_items")
        if failures:
            resp["failed_items"] = failures
        # 复用 /mmx image 指令的落地逻辑：先下载到 AstrBot 临时目录，失败才回退远程链接
        try:
            saved = await self._api.save(
                result, out_dir=self._cache_dir, prefix="mmx_image"
            )
        except Exception as e:
            logger.warning(f"[mmx] 图片下载到本地失败，仅返回远程链接: {e}")
        else:
            if saved:
                resp["file_paths"] = saved
                resp["hint"] = (
                    "图片已保存到本地。发送图片时必须使用 file_paths 中的本地路径，"
                    "不要使用 image_urls 远程链接（接收端可能无法下载）。"
                )
        return tool_result(json.dumps(resp, ensure_ascii=False))
