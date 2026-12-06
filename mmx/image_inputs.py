"""开放平台图片输入与 H3 输出尺寸校验。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .errors import ErrorCategory, MiniMaxError
from .utils import is_url, resolve_local_input_path


H3_EDIT_MAX_BYTES = 64 * 1024 * 1024
_IMAGE_MIME = {
    "image/jpg",
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
}
_DATA_HEADER = re.compile(r"data:(image/[a-z]+);base64,")
_BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class ImageInputError(MiniMaxError, ValueError):
    """图片 API 和 SDK 共用的本地参数错误。"""

    def __init__(self, message: str):
        super().__init__(ErrorCategory.USAGE, message)


def h3_size_options(
    size: str | None,
    width: int | None,
    height: int | None,
    aspect_ratio: str | None,
    area: str | None,
    *,
    n: int,
    response_format: str,
    prompt_optimizer: bool,
) -> dict[str, str]:
    """校验 H3 的两种尺寸写法并生成对应的 JSON 字段。"""
    if size is not None and width is not None:
        raise ImageInputError("size 不能与 width/height 同时使用")
    if size not in (None, "auto"):
        match = re.fullmatch(r"([0-9]+)x([0-9]+)", size)
        if not match:
            raise ImageInputError("size 必须为 auto 或 宽x高，如 2720x1536")
        width, height = map(int, match.groups())

    options = {}
    if width is not None and height is not None:
        if area is not None or aspect_ratio is not None:
            raise ImageInputError(
                "显式尺寸不能与 area/resolution 或 aspect_ratio 同时使用"
            )
        pixels = width * height
        if not 655_360 <= pixels <= 20_000_000 or max(width, height) > 3 * min(
            width, height
        ):
            raise ImageInputError(
                "H3 尺寸面积须为 655360-20000000 像素，宽高比须为 1:3 到 3:1"
            )
        options["size"] = f"{width}x{height}"
    else:
        if size == "auto":
            options["size"] = size
        if aspect_ratio is not None:
            if aspect_ratio != "auto":
                match = re.fullmatch(r"([0-9]{1,3}):([0-9]{1,3})", aspect_ratio)
                if not match:
                    raise ImageInputError("H3 aspect_ratio 必须为 auto 或 X:Y")
                x, y = map(int, match.groups())
                if not 1 <= min(x, y) <= max(x, y) <= 300 or max(x, y) > 3 * min(x, y):
                    raise ImageInputError(
                        "H3 aspect_ratio 两项须为 1-300，比例须为 1:3 到 3:1"
                    )
            options["aspect_ratio"] = aspect_ratio
        if not prompt_optimizer and aspect_ratio in (None, "auto"):
            raise ImageInputError(
                "H3 关闭提示词优化时必须指定 --aspect-ratio X:Y 或显式尺寸"
            )
        if area is not None:
            options["area"] = area
        pixels = {"1K": 1024**2, "2K": 2048**2, "4K": 4096**2}[area or "4K"]

    if response_format == "base64" and n * pixels > 80_000_000:
        raise ImageInputError("H3 base64 输出的总面积不能超过 80000000 像素")
    return options


def reference_list(value: object) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= 16:
        raise ImageInputError("reference_images 必须为含 1-16 张参考图的列表")
    if any(not isinstance(image, str) or not image.strip() for image in value):
        raise ImageInputError("reference_images 的每一项都必须是非空图片引用")
    return [image.strip() for image in value]


def subject_image_field(ref: dict) -> str:
    fields = ("image", "image_url", "image_file")
    if not isinstance(ref, dict) or ref.keys() - {"type", *fields}:
        raise ImageInputError("subject_reference 项无效")
    keys = [key for key in fields if key in ref]
    if len(keys) != 1:
        raise ImageInputError("subject_reference 项需要一个图片字段")
    return keys[0]


def _body_too_large() -> ImageInputError:
    return ImageInputError(
        "H3 编辑 JSON 请求体不能超过 64 MiB；请改用公网 URL 或 mm_file:// 引用"
    )


def _json_size(value: object) -> int:
    # 使用发送请求的 httpx 编码器，计入当前版本的空格、转义和 UTF-8 字节。
    return len(httpx.Request("POST", "/", json=value).content)


def _local_image_uri(path: Path, remaining: int) -> str:
    mime, _ = mimetypes.guess_type(path.name)
    if mime not in _IMAGE_MIME:
        raise ImageInputError("H3 参考图须为 JPG、PNG、WEBP、HEIC 或 HEIF")
    prefix = f"data:{mime};base64,"
    size = path.stat().st_size
    if len(prefix) + 4 * ((size + 2) // 3) > remaining:
        raise _body_too_large()
    with path.open("rb") as source:
        raw = source.read(size + 1)
    if not raw:
        raise ImageInputError("H3 参考图文件不能为空")
    if len(raw) > size:
        raise ImageInputError("读取期间参考图大小发生变化")
    return prefix + base64.b64encode(raw).decode("ascii")


async def h3_edit_images(
    body: dict,
    references: list[str],
    data_dir: str | None,
    extra_dirs: list[str] | None,
) -> list[dict[str, str]]:
    """在整个 JSON 的剩余预算内按顺序解析图片，URL 和文件 ID 不下载。"""
    images = [{"image_url": ""} for _ in references]
    remaining = H3_EDIT_MAX_BYTES - _json_size({**body, "images": images})
    if remaining < 0:
        raise _body_too_large()
    for slot, image in zip(images, references, strict=True):
        if is_url(image) or image.startswith("mm_file://"):
            if len(image) > remaining:
                raise _body_too_large()
            if is_url(image):
                if not urlsplit(image).hostname:
                    raise ImageInputError("参考图 URL 缺少主机名")
            elif not re.fullmatch(r"mm_file://[^/\s?#]+", image):
                raise ImageInputError("mm_file:// 需要一个已上传图片的 file_id")
            used = _json_size(image) - 2
        elif image.startswith("data:"):
            used = len(image)
            if used > remaining:
                raise _body_too_large()
            header = _DATA_HEADER.match(image)
            if (
                not header
                or header[1] not in _IMAGE_MIME
                or (len(image) - header.end()) % 4
                or not _BASE64.fullmatch(image, header.end())
            ):
                raise ImageInputError("H3 参考图需要有效的图片 base64 data URI")
        else:
            path = resolve_local_input_path(
                image, data_dir=data_dir, extra_allowed_dirs=extra_dirs, label="参考图"
            )
            image = await asyncio.to_thread(_local_image_uri, path, remaining)
            used = len(image)
        remaining -= used
        if remaining < 0:
            raise _body_too_large()
        slot["image_url"] = image
    return images
