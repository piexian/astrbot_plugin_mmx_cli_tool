"""Shared video mode checks before resolving inputs or submitting generation."""

from __future__ import annotations

from dataclasses import dataclass


_VIDEO_RATIOS = ("adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16")


@dataclass(frozen=True)
class H3VideoModel:
    """分辨率首项为插件默认值。"""

    resolutions: tuple[str, ...] = ("768P", "480P")
    min_duration: int = 4
    adaptive_reference: bool = True

    def parameters(
        self,
        model: str,
        *,
        resolution: str | None,
        duration: int | None,
        ratio: str | None,
        has_frame: bool,
        has_reference: bool,
    ) -> dict[str, str | int]:
        resolution = self.resolutions[0] if resolution is None else resolution
        if resolution not in self.resolutions:
            raise ValueError(f"{model} resolution 只支持 {'、'.join(self.resolutions)}")
        duration = 5 if duration is None else duration
        if type(duration) is not int or not self.min_duration <= duration <= 15:
            raise ValueError(f"{model} duration 需为 {self.min_duration}-15 秒的整数")

        if has_frame and has_reference:
            raise ValueError("H3 帧输入与参考媒体不能同时使用")
        allow_adaptive = has_frame or (has_reference and self.adaptive_reference)
        if ratio is None:
            ratio = "adaptive" if allow_adaptive else "16:9"
        elif ratio not in _VIDEO_RATIOS:
            raise ValueError(f"{model} ratio 无效：{ratio}，可选 {', '.join(_VIDEO_RATIOS)}")
        elif ratio == "adaptive" and not allow_adaptive:
            raise ValueError(f"{model} 在此输入模式下需要具体比例，不能使用 adaptive")
        return {
            "resolution": resolution,
            "duration": duration,
            "ratio": "adaptive" if has_frame else ratio,
        }


_H3_CN = {
    "MiniMax-H3": H3VideoModel(("2K", "768P")),
    "MiniMax-H3-Highspeed": H3VideoModel(),
    "MiniMax-H3-Lite": H3VideoModel(adaptive_reference=False),
    "MiniMax-H3-Max": H3VideoModel(min_duration=5),
}
_H3_GLOBAL = {
    **_H3_CN,
    "MiniMax-H3": H3VideoModel(("2K", "768P", "480P")),
    "MiniMax-H3-Max-Turbo": _H3_CN["MiniMax-H3-Max"],
    "MiniMax-H3-MG": H3VideoModel(("768P", "2K")),
    "MiniMax-H3-NC": _H3_CN["MiniMax-H3-Lite"],
}
_H3_BY_REGION = {"cn": _H3_CN, "global": _H3_GLOBAL}
_H3_VIDEO_NAMES = frozenset(name.lower() for name in _H3_GLOBAL)


def is_h3_video_model_name(model: str) -> bool:
    """按名称识别任一区域支持的 H3 视频模型。"""
    return model.strip().lower() in _H3_VIDEO_NAMES


def h3_video_model(model: str | None, region: str) -> H3VideoModel | None:
    """返回当前区域的 H3 能力；旧视频模型走 V1。"""
    if model is None:
        return None
    if not isinstance(model, str):
        raise ValueError("model 必须为字符串")
    capabilities = _H3_BY_REGION[region].get(model)
    if capabilities is not None:
        return capabilities
    if model in _H3_GLOBAL:
        raise ValueError(f"{region} 区域不支持视频模型 {model}")
    if model.startswith("MiniMax-H3-"):
        raise ValueError(f"{model} 不是受支持的 H3 视频模型")
    return None


def validate_reference_media(images, videos, audios) -> None:
    """在解析输入前检查 H3 参考媒体列表。"""
    for name, values, limit in (
        ("reference_images", images, 9),
        ("reference_videos", videos, 3),
        ("reference_audios", audios, 3),
    ):
        if values is None:
            continue
        if not isinstance(values, list):
            raise ValueError(f"{name} 必须为列表")
        if len(values) > limit:
            raise ValueError(f"{name} 最多支持 {limit} 项")
        if any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"{name} 每项必须是非空字符串")


class VideoInputError(ValueError):
    def __init__(self, error: str, hint: str, example: dict):
        super().__init__(error)
        self.payload = {
            "ok": False,
            "error": error,
            "hint": hint,
            "example": example,
            "docs": "https://platform.minimaxi.com/docs/api-reference/video-generation",
        }


def validate_video_mode(first_frame, last_frame, subject_image, model, *, h3: bool) -> None:
    if last_frame and not first_frame and not h3:
        raise VideoInputError(
            "SEF 模式需要同时提供 firstFrame 和 lastFrame",
            "请同时提供 firstFrame（起始帧）和 lastFrame（结束帧）来启用首尾帧插值模式",
            {
                "prompt": "Walk forward",
                "firstFrame": "start.jpg",
                "lastFrame": "end.jpg",
            },
        )
    if (first_frame or last_frame) and subject_image:
        raise VideoInputError(
            "firstFrame/lastFrame 与 subjectImage 不能同时使用",
            "首尾帧插值（SEF）和角色一致性（S2V）是两种独立模式，请选择其一",
            {
                "prompt": "A person walking",
                "firstFrame": "start.jpg",
                "lastFrame": "end.jpg",
            },
        )
    if model and "Fast" in model and not first_frame:
        raise VideoInputError(
            f"{model} 模型需要提供 firstFrame",
            "Fast 模型属于 I2V 模式，必须提供 firstFrame（起始帧图片）",
            {"prompt": "A cat running", "firstFrame": "cat.jpg", "model": model},
        )
    if h3 and subject_image:
        raise VideoInputError(
            f"{model} 不支持 subjectImage",
            "H3 视频不支持角色一致性（S2V）。请改用参考图片，或移除 subjectImage。",
            {"prompt": "A detective walking", "model": model},
        )
