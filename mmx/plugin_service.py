"""AstrBot 原生 MiniMax 服务及其业务生命周期。"""

from __future__ import annotations

import asyncio
import copy
import math
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from functools import wraps
from pathlib import Path
from types import CoroutineType, EllipsisType
from typing import TYPE_CHECKING, Any, Concatenate, Literal

from ..service_protocol import JsonObject, MiniMaxProtocol, _Pronunciation
from .apis.transcription import TranscriptionOptions
from .errors import ErrorCategory, MiniMaxError
from .matrix import LOGIN_HINT
from .utils import (
    is_url,
    resolve_data_path,
    resolve_image,
    resolve_local_input_path,
)
from .video_business import validate_reference_media

FEATURES = (
    "image.generate",
    "image.search",
    "image.reverse_search",
    "video.generate",
    "video.tasks",
    "audio.synthesize",
    "audio.transcribe",
    "audio.voices",
    "audio.music_generate",
    "audio.sound_effect",
    "web.search",
    "image.describe",
    "file.upload",
    "file.list",
    "file.delete",
    "quota.query",
)


class ServiceError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _text(value, name: str, *, max_length: int | None = None):
    if (
        not isinstance(value, str)
        or not value.strip()
        or (max_length and len(value) > max_length)
    ):
        raise ValueError(
            f"{name} 必须为非空字符串"
            + (f"，最长 {max_length} 字符" if max_length else "")
        )
    return value


def _timeout(value):
    if value is not None and (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError("timeout 必须为有限非负秒数或 None")


def _optional_texts(**options: object) -> None:
    for name, value in options.items():
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} 必须为字符串")


def _business(*, open_key: bool):
    def decorate[R, **P](
        method: Callable[Concatenate[MiniMaxService, P], Awaitable[R]],
    ) -> Callable[Concatenate[MiniMaxService, P], CoroutineType[Any, Any, R]]:
        @wraps(method)
        async def call(self: MiniMaxService, /, *args: P.args, **kwargs: P.kwargs) -> R:
            with self._operation():
                self._check(open_key=open_key)
                return copy.deepcopy(await method(self, *args, **kwargs))

        return call

    return decorate


class MiniMaxService:
    def __init__(self, plugin, *, configured: bool):
        self._plugin = plugin
        self._instance_id = uuid.uuid4().hex
        self._configured = configured
        self._state = "initializing"
        self._reason = None
        self._changed = asyncio.Event()
        self._active: dict[asyncio.Event, asyncio.Task | None] = {}

    async def get_status(self) -> JsonObject:
        self._check_closed()
        return {
            "api_version": 1,
            "instance_id": self._instance_id,
            "state": self._state,
            "ready": self._state == "ready",
            "reason": self._reason,
        }

    async def capabilities(self) -> JsonObject:
        self._check_closed()
        return {"api_version": 1, "features": list(FEATURES)}

    def _initialize(self):
        if self._state != "initializing":
            return
        self._state = "ready" if self._configured else "unavailable"
        self._reason = None if self._configured else "missing_api_key"
        self._changed.set()

    def _set_configured(self, configured: bool):
        """登录获取或失去 API Key 后同步就绪状态（仅在 ready/unavailable 间切换）。"""
        self._configured = configured
        if self._state not in ("ready", "unavailable"):
            return
        self._state = "ready" if configured else "unavailable"
        self._reason = None if configured else "missing_api_key"
        self._changed.set()

    def _check_closed(self):
        if self._state in ("closing", "closed"):
            raise ServiceError("service_closed")

    def _check(self, *, open_key=True):
        self._check_closed()
        if self._state == "initializing" or (open_key and not self._configured):
            raise ServiceError("not_ready")

    @contextmanager
    def _operation(self, *, cancel_on_close=True):
        self._check_closed()
        done = asyncio.Event()
        self._active[done] = asyncio.current_task() if cancel_on_close else None
        try:
            yield
        finally:
            del self._active[done]
            done.set()

    @contextmanager
    def _media_operation(self):
        """让宿主按取消处理卸载中的媒体调用，不发送完成唤醒。"""
        try:
            with self._operation():
                yield
                self._check_closed()
        except ServiceError as exc:
            if exc.code != "service_closed":
                raise
            raise asyncio.CancelledError("插件已卸载") from exc

    async def wait_ready(self, timeout: float | None = None) -> JsonObject:
        with self._operation(cancel_on_close=False):
            _timeout(timeout)
            try:
                async with asyncio.timeout(timeout):
                    while self._state != "ready":
                        self._check_closed()
                        self._changed.clear()
                        await self._changed.wait()
                    return await self.get_status()
            except TimeoutError:
                self._check_closed()
                raise

    def _begin_close(self):
        if self._state == "closed":
            return
        self._state, self._reason = "closing", "service_closed"
        self._changed.set()

    async def _drain(self):
        operations = list(self._active.items())
        for _, task in operations:
            if task is not None:
                task.cancel()
        # 只等待服务调用退出，不等待调用者捕获取消后的其他工作。
        await asyncio.gather(*(done.wait() for done, _ in operations))

    def _finish_close(self):
        self._state, self._reason = "closed", "service_closed"
        self._changed.set()

    @_business(open_key=False)
    async def generate_image(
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
        subject_reference: list[dict[str, str | list[str]]] | None = None,
        subject_ref: str | None = None,
        reference_images: list[str] | EllipsisType = ...,
        seed: int | None = None,
    ) -> JsonObject:
        return await self._plugin._image.generate(
            prompt,
            model=model,
            n=n,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            width=width,
            height=height,
            size=size,
            area=area,
            response_format=response_format,
            prompt_optimizer=prompt_optimizer,
            aigc_watermark=aigc_watermark,
            subject_reference=subject_reference,
            subject_ref=subject_ref,
            reference_images=reference_images,
            seed=seed,
            _before_submit=lambda route: self._check(open_key=route != "matrix"),
        )

    @asynccontextmanager
    async def _matrix_operation(self):
        async with self._plugin._matrix_login() as available:
            self._check_closed()
            if not available:
                raise MiniMaxError(ErrorCategory.AUTH, LOGIN_HINT)
            yield self._plugin._matrix

    @_business(open_key=False)
    async def search_images(
        self,
        query: str,
        *,
        prompt: str | None = None,
        providers: list[str] | None = None,
    ) -> list[JsonObject]:
        _text(query, "query")
        _optional_texts(prompt=prompt)
        if providers is not None:
            if not isinstance(providers, list):
                raise ValueError("providers 必须为字符串列表")
            for provider in providers:
                _text(provider, "provider")
        async with self._matrix_operation() as matrix:
            return await matrix.images_search_and_download(query, prompt, providers)

    @_business(open_key=False)
    async def reverse_search_image(self, image: str) -> list[JsonObject]:
        _text(image, "image")
        async with self._matrix_operation() as matrix:
            image_url = await self._plugin._reverse_image_tool.resolve_image_url(image)
            self._check_closed()
            return await matrix.image_reverse_search(image_url)

    @_business(open_key=False)
    async def generate_music(
        self,
        prompt: str,
        *,
        lyrics: str | None = None,
        audio_format: Literal["mp3", "wav"] = "mp3",
    ) -> JsonObject:
        _text(prompt, "prompt")
        _optional_texts(lyrics=lyrics)
        if audio_format not in ("mp3", "wav"):
            raise ValueError("audio_format 只支持 mp3 或 wav")
        async with self._matrix_operation() as matrix:
            return await matrix.batch_text_to_music(prompt, lyrics, audio_format)

    @_business(open_key=False)
    async def generate_sound_effect(self, prompt: str) -> JsonObject:
        _text(prompt, "prompt")
        async with self._matrix_operation() as matrix:
            return await matrix.batch_text_to_audio(prompt)

    async def _image_refs(self, refs):
        if not isinstance(refs, list):
            raise ValueError("subject_reference 必须为字典列表")
        resolved = []
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) - {
                "type",
                "image",
                "image_url",
                "image_file",
            }:
                raise ValueError("subject_reference 项无效")
            item = {"type": ref.get("type", "character")}
            fields = [k for k in ("image", "image_url", "image_file") if k in ref]
            if len(fields) != 1:
                raise ValueError("subject_reference 项需要一个图片字段")
            key = fields[0]
            value = ref[key]
            if isinstance(value, list):
                item[key] = [await self._resolve_image(v) for v in value]
            else:
                item[key] = await self._resolve_image(value)
            resolved.append(item)
        return resolved

    async def _resolve_image(self, value):
        _text(value, "image")
        p = self._plugin
        return await resolve_image(
            value, data_dir=str(p._plugin_data_dir), extra_allowed_dirs=p._extra_dirs
        )

    @_business(open_key=True)
    async def generate_video(
        self,
        prompt: str,
        *,
        subject_image: str | None = None,
        model: str | None = None,
        first_frame_image: str | None = None,
        last_frame_image: str | None = None,
        subject_reference: list[dict[str, str | list[str]]] | None = None,
        callback_url: str | None = None,
        reference_images: list[str] | None = None,
        reference_videos: list[str] | None = None,
        reference_audios: list[str] | None = None,
        duration: int | None = None,
        ratio: Literal["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]
        | None = None,
        resolution: Literal["480P", "768P", "2K"] | None = None,
    ) -> JsonObject:
        p = self._plugin
        _text(prompt, "prompt")
        if subject_image and subject_reference:
            raise ValueError("subject_image 与 subject_reference 不能同时使用")
        _optional_texts(
            model=model, ratio=ratio, resolution=resolution, callback_url=callback_url
        )
        validate_reference_media(reference_images, reference_videos, reference_audios)
        model, _ = p._video.resolve_generation_model(
            model, first_frame_image, last_frame_image, subject_image or subject_reference
        )
        if first_frame_image:
            first_frame_image = await self._resolve_image(first_frame_image)
        if last_frame_image:
            last_frame_image = await self._resolve_image(last_frame_image)
        if reference_images:
            reference_images = [await self._resolve_image(v) for v in reference_images]
        for name, items in (("reference_videos", reference_videos), ("reference_audios", reference_audios)):
            for value in items or []:
                if not isinstance(value, str) or not (
                    is_url(value) or value.startswith("mm_file://")
                ):
                    raise ValueError(f"{name} 仅支持 URL 或 mm_file:// ID")
        if subject_image:
            subject_reference = [
                {
                    "type": "character",
                    "image": [await self._resolve_image(subject_image)],
                }
            ]
        elif subject_reference:
            subject_reference = await self._image_refs(subject_reference)
        self._check()
        return await p._video.generate(
            prompt,
            model=model,
            first_frame_image=first_frame_image,
            last_frame_image=last_frame_image,
            subject_reference=subject_reference,
            callback_url=callback_url,
            reference_images=reference_images,
            reference_videos=reference_videos,
            reference_audios=reference_audios,
            duration=duration,
            ratio=ratio,
            resolution=resolution,
        )

    @_business(open_key=True)
    async def get_video_task(
        self, task_id: str, model: str | None = None
    ) -> JsonObject:
        _text(task_id, "task_id")
        _optional_texts(model=model)
        p = self._plugin
        return await p._video.get_task(task_id, model=model)

    @_business(open_key=True)
    async def wait_video_task(
        self,
        task_id: str,
        *,
        poll_interval: float | None = None,
        timeout: float | None = None,
        model: str | None = None,
    ) -> JsonObject:
        _text(task_id, "task_id")
        _optional_texts(model=model)
        p = self._plugin
        interval = p._video_poll_interval if poll_interval is None else poll_interval
        deadline = p._video_timeout if timeout is None else timeout
        _timeout(deadline)
        if (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or not math.isfinite(interval)
            or interval <= 0
        ):
            raise ValueError("poll_interval 必须为有限正数")
        return await p._video.wait_for_completion(
            task_id,
            poll_interval=interval,
            timeout=deadline,
            model=model,
        )

    @_business(open_key=True)
    async def download_video(
        self, file_id: str, *, out: str | None = None, video_url: str | None = None
    ) -> JsonObject:
        p = self._plugin
        if not video_url:
            _text(file_id, "file_id")
        elif not isinstance(video_url, str) or not is_url(video_url):
            raise ValueError("video_url 必须为 HTTP(S) URL")
        if out is None:
            path = p._cache_dir / f"mmx_video_{uuid.uuid4().hex}.mp4"
        else:
            _text(out, "out")
            if Path(out).is_absolute() or ":" in out or ".." in Path(out).parts:
                raise ValueError("out 必须为插件数据目录内相对路径")
            path = resolve_data_path(str(p._plugin_data_dir), out)
            if path is None or path.is_dir():
                raise ValueError("out 必须为插件数据目录内文件")
        path.parent.mkdir(parents=True, exist_ok=True)
        saved = await p._video.download(file_id, str(path), video_url=video_url)
        return {"ok": True, "file_path": saved}

    @_business(open_key=True)
    async def synthesize_speech(
        self,
        text: str,
        *,
        model: str | None = None,
        voice: str | None = None,
        speed: float | None = None,
        volume: float | None = None,
        pitch: float | None = None,
        emotion: str | None = None,
        text_normalization: bool = False,
        latex_read: bool = False,
        audio_format: Literal[
            "mp3", "pcm", "flac", "wav", "pcmu_raw", "pcmu_wav", "opus"
        ] = "mp3",
        sample_rate: int = 32000,
        bitrate: int = 128000,
        channels: int = 1,
        language: str | None = None,
        subtitles: bool = False,
        pronunciation: _Pronunciation | None = None,
    ) -> JsonObject:
        _text(text, "text", max_length=10000)
        p = self._plugin
        model = model or p._default_speech_model or None
        voice = voice or p._default_speech_voice or "English_expressive_narrator"
        _optional_texts(model=model, voice=voice, emotion=emotion, language=language)
        if audio_format not in (
            "mp3",
            "pcm",
            "flac",
            "wav",
            "pcmu_raw",
            "pcmu_wav",
            "opus",
        ):
            raise ValueError("audio_format 无效")
        for name, flag in (
            ("text_normalization", text_normalization), ("latex_read", latex_read), ("subtitles", subtitles)
        ):
            if type(flag) is not bool:
                raise ValueError(f"{name} 必须为布尔值")
        for name, number in (("sample_rate", sample_rate), ("bitrate", bitrate), ("channels", channels)):
            if type(number) is not int or number <= 0:
                raise ValueError(f"{name} 必须为正整数")
        for name, value in (("speed", speed), ("volume", volume), ("pitch", pitch)):
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} 必须为有限数值")
        return await p._speech.synthesize(
            text,
            model=model,
            voice=voice,
            speed=speed,
            volume=volume,
            pitch=pitch,
            emotion=emotion,
            text_normalization=text_normalization,
            latex_read=latex_read,
            audio_format=audio_format,
            sample_rate=sample_rate,
            bitrate=bitrate,
            channels=channels,
            language=language,
            subtitles=subtitles,
            pronunciation=pronunciation,
        )

    @_business(open_key=True)
    async def list_voices(self) -> JsonObject:
        return await self._plugin._speech.list_voices()

    @_business(open_key=True)
    async def transcribe(
        self,
        file: str,
        *,
        model: str | None = None,
        response_format: Literal["json", "verbose_json", "srt", "vtt"] = "json",
        language: str | None = None,
        timestamp_level: Literal["", "sentence", "word"] | None = None,
        stream: bool = False,
        out: str | None = None,
    ) -> JsonObject:
        p = self._plugin
        options = TranscriptionOptions(
            model=model or p._transcription.default_model,
            response_format=response_format,
            language=language,
            timestamp_level=timestamp_level,
            stream=stream,
        )
        return await p._transcription.run(file, options, out=out)

    @_business(open_key=True)
    async def search(self, query: str) -> JsonObject:
        _text(query, "query")
        return await self._plugin._search.query(query)

    @_business(open_key=True)
    async def describe_image(
        self,
        image: str | None = None,
        prompt: str = "Describe the image.",
        file_id: str | None = None,
    ) -> JsonObject:
        p = self._plugin
        _text(prompt, "prompt")
        if image and file_id:
            raise ValueError("image 与 file_id 不能同时使用")
        if image is not None:
            _text(image, "image")
        if file_id is not None:
            _text(file_id, "file_id")
        return await p._vision.describe(
            image,
            prompt,
            file_id=file_id,
            data_dir=str(p._plugin_data_dir),
            extra_allowed_dirs=p._extra_dirs,
        )

    @_business(open_key=True)
    async def get_quota(self) -> JsonObject:
        p = self._plugin
        # Same configured keys as the Tool/command; never reveal keys in the result.
        keys = (
            [s.key for s in p._key_pool._states] if p._key_pool else [p._client.api_key]
        )
        requests = [asyncio.create_task(p._quota.info(key)) for key in keys]
        try:
            results = await asyncio.gather(*requests)
            return {
                "accounts": [{"index": i + 1, "data": r} for i, r in enumerate(results)]
            }
        finally:
            for request in requests:
                if not request.done():
                    request.cancel()
            await asyncio.gather(*requests, return_exceptions=True)

    @_business(open_key=True)
    async def upload_file(
        self, file_path: str, purpose: str = "retrieval"
    ) -> JsonObject:
        p = self._plugin
        _text(file_path, "file_path")
        _text(purpose, "purpose")
        path = resolve_local_input_path(
            file_path,
            data_dir=str(p._plugin_data_dir),
            extra_allowed_dirs=p._extra_dirs,
        )
        return await p._files.upload(str(path), purpose=purpose)

    @_business(open_key=True)
    async def list_files(self) -> JsonObject:
        return await self._plugin._files.list()

    @_business(open_key=True)
    async def delete_file(self, file_id: str | int) -> JsonObject:
        if isinstance(file_id, bool) or not isinstance(file_id, (str, int)):
            raise ValueError("file_id 必须为数字")
        return await self._plugin._files.delete(file_id)


if TYPE_CHECKING:
    _protocol_check: MiniMaxProtocol = MiniMaxService(None, configured=False)
