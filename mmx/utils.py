"""MiniMax 工具共享实用函数。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import os
import re
import shlex
import tempfile
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname


def get_shared_temp_dir() -> str:
    """返回 AstrBot 临时目录（不可用时回退到系统临时目录下的插件专属子目录）。

    AstrBot 会把聊天中下载的图片保存到该目录，LLM 工具收到的本地图片路径
    通常位于此处，因此路径安全校验需要把它列为额外允许的根目录。
    """
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

        temp_dir = get_astrbot_temp_path()
    except Exception:
        temp_dir = os.path.join(tempfile.gettempdir(), "astrbot_plugin_mmx_cli_tool")
    os.makedirs(temp_dir, exist_ok=True)
    return temp_dir


def split_command_tokens(text: str) -> list[str]:
    """按 shell 语义切分命令参数，仅将双引号视为引用符。

    标准 ``shlex.split`` 在 POSIX 模式下会把单引号当作成对引用符，
    导致 prompt 中常见的英文撇号（如 ``cat's``、``rock 'n' roll``）触发
    ``ValueError: No closing quotation``。这里禁用单引号引用，让撇号可
    自由出现在提示词中，同时保留双引号包裹带空格参数的能力。
    """
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.quotes = '"'
    lexer.commenters = ""
    return list(lexer)


def is_safe_data_path(base_dir: str, path: str) -> bool:
    """校验 ``path`` 解析后是否位于 ``base_dir`` 之内（防止路径穿越）。

    用于约束由 LLM 工具参数或外部输入提供的本地文件路径，拒绝绝对路径
    逃逸与 ``..`` 段穿越，避免读取受信任数据目录之外的任意宿主文件。
    """
    return resolve_data_path(base_dir, path) is not None


def resolve_data_path(base_dir: str, path: str) -> Path | None:
    """Resolve ``path`` only when it stays inside ``base_dir``."""
    base = Path(base_dir).resolve()
    target = (base / _strip_file_scheme(path)).resolve()
    if target == base or base in target.parents:
        return target
    return None


def resolve_existing_data_path(
    base_dir: str,
    path: str,
    extra_allowed_dirs: Iterable[str] | None = None,
) -> Path | None:
    """Resolve ``path`` against each allowed root, preferring a target that exists.

    ``resolve_data_path`` 只校验包含性，相对路径总是先命中 ``base_dir``
    候选；这里依次尝试所有允许的根目录，优先返回真实存在的文件，
    都不存在时回退到 ``base_dir`` 候选（用于报错信息）。
    """
    candidates = [resolve_data_path(base_dir, path)]
    candidates.extend(
        resolve_data_path(extra_dir, path) for extra_dir in extra_allowed_dirs or ()
    )
    valid = [candidate for candidate in candidates if candidate is not None]
    if not valid:
        return None
    return next((candidate for candidate in valid if candidate.is_file()), valid[0])


def resolve_local_input_path(
    path: str,
    *,
    data_dir: str | None = None,
    allow_trusted_local_path: bool = False,
    extra_allowed_dirs: Iterable[str] | None = None,
    label: str = "文件",
) -> Path:
    """Resolve a local input file without allowing untrusted host file reads.

    ``extra_allowed_dirs`` 仅在提供 ``data_dir`` 时生效（作为数据目录之外
    的额外允许根目录）；``data_dir=None`` 时本地路径只能由
    ``allow_trusted_local_path=True`` 放行。
    """
    target: Path | None = None
    if data_dir is not None:
        target = resolve_existing_data_path(data_dir, path, extra_allowed_dirs)
        if target is None:
            raise ValueError(
                f"{label} 必须位于插件数据目录或 AstrBot 临时目录内，"
                "不允许绝对路径或 .. 穿越"
            )
    elif allow_trusted_local_path:
        target = Path(_strip_file_scheme(path)).resolve()
    else:
        raise ValueError(f"{label} 不允许读取插件数据目录之外的本地路径")

    if not target.is_file():
        raise FileNotFoundError(f"{label}不存在: {path}")
    return target


def _strip_file_scheme(path: str) -> str:
    value = str(path).strip()
    if value.startswith("file://"):
        parsed = urlparse(value)
        if parsed.netloc and parsed.netloc != "localhost":
            return f"//{parsed.netloc}{unquote(parsed.path)}"
        return url2pathname(parsed.path)
    return value


def is_url(s: str) -> bool:
    """判断字符串是否为 HTTP(S) URL。"""
    return s.startswith("http://") or s.startswith("https://")


async def resolve_image(
    image: str,
    *,
    data_dir: str | None = None,
    allow_trusted_local_path: bool = False,
    extra_allowed_dirs: Iterable[str] | None = None,
) -> str:
    """将图片路径或 URL 统一处理（对齐 mmx-cli Rn 函数）。

    - URL → 原样返回
    - data: URI → 原样返回
    - 本地文件路径 → 读取并转为 data:image/...;base64,... 格式
    """
    if image.startswith("data:"):
        return image

    if image.startswith("base64://"):
        return f"data:image/jpeg;base64,{image.removeprefix('base64://')}"

    # URL 原样返回
    if is_url(image):
        return image

    # 本地文件 → Data URI
    p = resolve_local_input_path(
        image,
        data_dir=data_dir,
        allow_trusted_local_path=allow_trusted_local_path,
        extra_allowed_dirs=extra_allowed_dirs,
        label="图片文件",
    )

    mime, _ = mimetypes.guess_type(p.name)
    if not mime:
        mime = "image/jpeg"

    raw = await asyncio.to_thread(p.read_bytes)
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


async def resolve_subject_reference(
    subject_ref: str,
    *,
    data_dir: str | None = None,
    allow_trusted_local_path: bool = False,
    extra_allowed_dirs: Iterable[str] | None = None,
) -> list[dict[str, str]]:
    """Build MiniMax subject_reference from mmx-cli-style subject-ref input."""
    ref_type, image = parse_subject_ref(subject_ref)
    item: dict[str, str] = {"type": ref_type}
    if is_url(image):
        item["image_url"] = image
    else:
        item["image_file"] = await resolve_image(
            image,
            data_dir=data_dir,
            allow_trusted_local_path=allow_trusted_local_path,
            extra_allowed_dirs=extra_allowed_dirs,
        )
    return [item]


def parse_subject_ref(value: str) -> tuple[str, str]:
    """解析角色类型和图片引用，保留 data URI 与 URL 中的逗号。"""
    if not re.match(r"\s*(?:type|image)=", value):
        return "character", value
    params = {}
    for part in re.split(r",(?=\s*(?:type|image)=)", value):
        key, sep, raw = part.partition("=")
        if sep:
            params[key.strip()] = raw.strip()
    return params.get("type") or "character", params.get("image", value)
