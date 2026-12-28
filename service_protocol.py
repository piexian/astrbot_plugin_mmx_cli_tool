"""MiniMax 原生服务契约。"""

from types import EllipsisType
from typing import Literal, Protocol

from astrbot.api.star import service_contract

type JsonValue = str | int | float | bool | None | list[JsonValue] | JsonObject
type JsonObject = dict[str, JsonValue]
type _PronunciationEntry = str | dict[str, str]
type _Pronunciation = str | list[_PronunciationEntry]


@service_contract("minimax")
class MiniMaxProtocol(Protocol):
    """MiniMax 多模态服务。所有方法只返回 JSON 数据，不发送聊天消息。"""

    async def get_status(self) -> JsonObject:
        """返回 api_version、instance_id、state、ready 和状态原因 reason。"""
        ...

    async def capabilities(self) -> JsonObject:
        """返回 api_version 和支持的功能名列表 features，不检查账号权限。"""
        ...

    async def wait_ready(self, timeout: float | None = None) -> JsonObject:
        """等待就绪并返回状态；timeout 以秒计，None 表示不限时，超时抛出 TimeoutError。"""
        ...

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
        """生成或编辑图片，返回图片 URL 或 Base64 数据。三个参考图参数互斥且均可省略。

        H3 编辑可传入 1–16 张 reference_images；显式传 None 或空列表会报错。
        """
        ...

    async def search_images(
        self,
        query: str,
        *,
        prompt: str | None = None,
        providers: list[str] | None = None,
    ) -> list[JsonObject]:
        """用 Matrix 按关键词搜图，返回含图片信息的结果列表。"""
        ...

    async def reverse_search_image(self, image: str) -> list[JsonObject]:
        """用 Matrix 查询图片出处，返回与图片 URL 或允许目录内图片匹配的网页列表。"""
        ...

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
        """提交视频任务，返回含 task_id 的结果。

        未指定模型时按首尾帧、角色或普通输入选默认模型；所选配置为空时不传模型。
        """
        ...

    async def get_video_task(
        self, task_id: str, model: str | None = None
    ) -> JsonObject:
        """查询视频任务状态；model=None 使用普通默认模型，空字符串按 V1 查询。"""
        ...

    async def wait_video_task(
        self,
        task_id: str,
        *,
        poll_interval: float | None = None,
        timeout: float | None = None,
        model: str | None = None,
    ) -> JsonObject:
        """轮询至视频完成；间隔与超时默认取配置（秒），model=None 用普通默认模型，空字符串走 V1。"""
        ...

    async def download_video(
        self, file_id: str, *, out: str | None = None, video_url: str | None = None
    ) -> JsonObject:
        """下载视频并返回 file_path；out 只接受数据目录内相对路径，省略时使用临时目录。

        V1 传文件 ID；H3 传 file_id=""，并用 video_url 指定直链。
        """
        ...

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
        """合成语音并返回音频数据。省略 model 或 voice 时沿用插件配置，未配置音色时使用 English_expressive_narrator。"""
        ...

    async def list_voices(self) -> JsonObject:
        """返回可用于语音合成的系统音色列表。"""
        ...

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
        """转写允许目录内的音频，返回文字或字幕及保存路径（如有）；stream 仅支持 json 且不能指定 out。"""
        ...

    async def generate_music(
        self,
        prompt: str,
        *,
        lyrics: str | None = None,
        audio_format: Literal["mp3", "wav"] = "mp3",
    ) -> JsonObject:
        """用 Matrix 按提示词和可选歌词生成音乐，返回含 output_url 的结果。"""
        ...

    async def generate_sound_effect(self, prompt: str) -> JsonObject:
        """用 Matrix 按提示词生成音效，返回含 output_url 的结果。"""
        ...

    async def search(self, query: str) -> JsonObject:
        """按关键词搜索网页，返回 MiniMax 的搜索结果。"""
        ...

    async def describe_image(
        self,
        image: str | None = None,
        prompt: str = "Describe the image.",
        file_id: str | None = None,
    ) -> JsonObject:
        """按提示词描述图片，image 和已上传的 file_id 必须且只能提供一个。"""
        ...

    async def get_quota(self) -> JsonObject:
        """返回 accounts 列表，每项含账号序号 index 和额度数据 data。"""
        ...

    async def upload_file(
        self, file_path: str, purpose: str = "retrieval"
    ) -> JsonObject:
        """按指定用途上传允许目录内的本地文件，返回远端文件信息。"""
        ...

    async def list_files(self) -> JsonObject:
        """返回账号已上传的文件列表。"""
        ...

    async def delete_file(self, file_id: str | int) -> JsonObject:
        """按数字文件 ID 删除远端文件，返回删除结果。"""
        ...
