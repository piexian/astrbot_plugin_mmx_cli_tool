"""AstrBot 原生 MiniMax 服务及其业务生命周期。"""

from __future__ import annotations

import asyncio
import copy
import inspect
import math
import uuid
from contextlib import asynccontextmanager, contextmanager
from functools import wraps
from pathlib import Path

from ..service_protocol import MiniMaxProtocol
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


def _optional_texts(options, names):
    for name in names:
        if options.get(name) is not None and not isinstance(options[name], str):
            raise ValueError(f"{name} 必须为字符串")


def _business(*, open_key: bool):
    def decorate(method):
        signature = inspect.signature(getattr(MiniMaxProtocol, method.__name__))

        @wraps(method)
        async def call(self, *args, **kwargs):
            with self._operation():
                self._check(open_key=open_key)
                signature.bind(self, *args, **kwargs)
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

    async def get_status(self) -> dict:
        self._check_closed()
        return {
            "api_version": 1,
            "instance_id": self._instance_id,
            "state": self._state,
            "ready": self._state == "ready",
            "reason": self._reason,
        }

    async def capabilities(self) -> dict:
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

    async def wait_ready(self, timeout=None) -> dict:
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
        self, prompt, *, subject_ref=None, reference_images=..., **options
    ) -> dict:
        return await self._plugin._image.generate(
            prompt,
            subject_ref=subject_ref,
            reference_images=reference_images,
            _before_submit=lambda route: self._check(open_key=route != "matrix"),
            **options,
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
        self, query: str, *, prompt: str | None = None, providers: list[str] | None = None
    ) -> list[dict]:
        _text(query, "query")
        _optional_texts({"prompt": prompt}, ("prompt",))
        if providers is not None:
            if not isinstance(providers, list):
                raise ValueError("providers 必须为字符串列表")
            for provider in providers:
                _text(provider, "provider")
        async with self._matrix_operation() as matrix:
            return await matrix.images_search_and_download(query, prompt, providers)

    @_business(open_key=False)
    async def reverse_search_image(self, image: str) -> list[dict]:
        _text(image, "image")
        async with self._matrix_operation() as matrix:
            image_url = await self._plugin._reverse_image_tool.resolve_image_url(image)
            self._check_closed()
            return await matrix.image_reverse_search(image_url)

    @_business(open_key=False)
    async def generate_music(
        self, prompt: str, *, lyrics: str | None = None, audio_format: str = "mp3"
    ) -> dict:
        _text(prompt, "prompt")
        _optional_texts({"lyrics": lyrics}, ("lyrics",))
        if audio_format not in ("mp3", "wav"):
            raise ValueError("audio_format 只支持 mp3 或 wav")
        async with self._matrix_operation() as matrix:
            return await matrix.batch_text_to_music(prompt, lyrics, audio_format)

    @_business(open_key=False)
    async def generate_sound_effect(self, prompt: str) -> dict:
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
    async def generate_video(self, prompt, *, subject_image=None, **options) -> dict:
        p = self._plugin
        _text(prompt, "prompt")
        refs = options.pop("subject_reference", None)
        first, last = options.get("first_frame_image"), options.get("last_frame_image")
        if subject_image and refs:
            raise ValueError("subject_image 与 subject_reference 不能同时使用")
        _optional_texts(options, ("model", "ratio", "resolution", "callback_url"))
        validate_reference_media(
            options.get("reference_images"),
            options.get("reference_videos"),
            options.get("reference_audios"),
        )
        options["model"], _ = p._video.resolve_generation_model(
            options.get("model"), first, last, subject_image or refs
        )
        for name in ("first_frame_image", "last_frame_image"):
            if options.get(name):
                options[name] = await self._resolve_image(options[name])
        if options.get("reference_images"):
            options["reference_images"] = [
                await self._resolve_image(v) for v in options["reference_images"]
            ]
        for name in ("reference_videos", "reference_audios"):
            for value in options.get(name) or []:
                if not isinstance(value, str) or not (
                    is_url(value) or value.startswith("mm_file://")
                ):
                    raise ValueError(f"{name} 仅支持 URL 或 mm_file:// ID")
        if subject_image:
            refs = [
                {
                    "type": "character",
                    "image": [await self._resolve_image(subject_image)],
                }
            ]
        elif refs:
            refs = await self._image_refs(refs)
        self._check()
        return await p._video.generate(prompt, subject_reference=refs, **options)

    @_business(open_key=True)
    async def get_video_task(self, task_id, model=None) -> dict:
        _text(task_id, "task_id")
        _optional_texts({"model": model}, ("model",))
        p = self._plugin
        return await p._video.get_task(task_id, model=model)

    @_business(open_key=True)
    async def wait_video_task(
        self, task_id, *, poll_interval=None, timeout=None, model=None
    ) -> dict:
        _text(task_id, "task_id")
        _optional_texts({"model": model}, ("model",))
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
    async def download_video(self, file_id, *, out=None, video_url=None) -> dict:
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
    async def synthesize_speech(self, text, **options) -> dict:
        _text(text, "text", max_length=10000)
        p = self._plugin
        options["model"] = options.get("model") or p._default_speech_model or None
        options["voice"] = (
            options.get("voice")
            or p._default_speech_voice
            or "English_expressive_narrator"
        )
        _optional_texts(options, ("model", "voice", "emotion", "language"))
        if options.get("audio_format", "mp3") not in (
            "mp3",
            "pcm",
            "flac",
            "wav",
            "pcmu_raw",
            "pcmu_wav",
            "opus",
        ):
            raise ValueError("audio_format 无效")
        for name in ("text_normalization", "latex_read", "subtitles"):
            if name in options and type(options[name]) is not bool:
                raise ValueError(f"{name} 必须为布尔值")
        for name in ("sample_rate", "bitrate", "channels"):
            if name in options and (
                type(options[name]) is not int or options[name] <= 0
            ):
                raise ValueError(f"{name} 必须为正整数")
        for name in ("speed", "volume", "pitch"):
            value = options.get(name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} 必须为有限数值")
        return await p._speech.synthesize(text, **options)

    @_business(open_key=True)
    async def list_voices(self) -> dict:
        return await self._plugin._speech.list_voices()

    @_business(open_key=True)
    async def transcribe(
        self,
        file,
        *,
        model=None,
        response_format="json",
        language=None,
        timestamp_level=None,
        stream=False,
        out=None,
    ) -> dict:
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
    async def search(self, query) -> dict:
        _text(query, "query")
        return await self._plugin._search.query(query)

    @_business(open_key=True)
    async def describe_image(
        self, image=None, prompt="Describe the image.", file_id=None
    ) -> dict:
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
    async def get_quota(self) -> dict:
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
    async def upload_file(self, file_path, purpose="retrieval") -> dict:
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
    async def list_files(self) -> dict:
        return await self._plugin._files.list()

    @_business(open_key=True)
    async def delete_file(self, file_id) -> dict:
        if isinstance(file_id, bool) or not isinstance(file_id, (str, int)):
            raise ValueError("file_id 必须为数字")
        return await self._plugin._files.delete(file_id)
