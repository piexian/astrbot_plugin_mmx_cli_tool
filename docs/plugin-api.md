# MiniMax 插件服务

## 获取和释放服务

在 AstrBot 4.30.4 及以上版本中，提供方 ID 为 `piexian/astrbot_plugin_mmx_cli_tool`，服务 ID 为 `minimax`。宿主只在插件初始化成功后发布服务，即使还没有配置 MiniMax 凭据，也能取得句柄。

从 0.7.x 升级时，请把旧的 `get_service()` 调用改为 `context.service.require()`；0.8.0 已移除旧入口。如果消费者必须依赖本插件，可以在自己的 `metadata.yaml` 中声明：

```yaml
dependencies:
  piexian/astrbot_plugin_mmx_cli_tool: ">=0.8.0,<0.9"
```

声明后，宿主要求提供方已经初始化且版本匹配，才会加载消费者。如果 MiniMax 只是可选功能，请省略这项依赖，按需获取服务。

```python
service = await context.service.require("piexian/astrbot_plugin_mmx_cli_tool", "minimax", timeout=5)
status = await service.get_status()
```

`context.service.probe(提供方 ID, 服务 ID)` 立即返回是否已发布。`require` 等待服务出现，`timeout=0` 只查一次；不可用时抛出 `astrbot.api.star.ServiceUnavailableError`。需要跟随重载的消费者可以在自己的 `initialize()` 中调用 `context.service.attach(component)`，由宿主自动注入和移除句柄：

```python
from astrbot.api.star import ServiceRequirement, requires_services

@requires_services([ServiceRequirement("minimax", "piexian/astrbot_plugin_mmx_cli_tool", "minimax")])
class MediaConsumer:
    async def on_services_ready(self):
        self.features = (await self.minimax.capabilities())["features"]

    async def on_services_lost(self):
        self.features = []
```

- `await get_status()` 返回 `api_version`、`instance_id`、`state`、`ready`、`reason`。`ready` 表示已配置开放平台 Key；没有 Key 时为 `unavailable` / `missing_api_key`。
- `await capabilities()` 返回 `api_version` 和 `features`。状态和能力都只读内存，不查询账号权限或远端余额。快照中的 `api_version=1` 不参与服务发现。
- `await wait_ready(timeout=5)` 等待开放平台 Key 可用，返回状态快照；超时抛 `TimeoutError`。仅使用 Matrix 的消费者无需等待 Key。

卸载时宿主先撤销句柄，包括已绑定的方法；此后查询状态也会抛出 `ServiceUnavailableError`。已经开始的 `wait_ready` 以 `code=service_closed` 退出，其他在途业务会被取消。插件等待这些调用退出后才关闭客户端，本地取消不会撤销已提交的远端任务。重载后重新取得的服务具有新的 `instance_id`。

## 业务方法

完整类型和默认值见[服务契约](../service_protocol.py)，该文件可独立导入，无需安装 AstrBot。所有方法都是异步方法，只返回 JSON 数据，不发送聊天消息或唤醒 Agent。AstrBot 4.30.4 在插件成功初始化后才会列出 `minimax` 服务。

请按契约传参并使用类型检查。服务装饰器不在运行时绑定参数，也不保证拦截未知关键字或缺参。服务仍会在提交前检查参数值、路径和所需权限。

```python
generate_image(prompt, *, subject_ref=None, reference_images=..., **options) -> dict
search_images(query, *, prompt=None, providers=None) -> list[dict]
reverse_search_image(image) -> list[dict]
generate_video(prompt, *, subject_image=None, **options) -> dict
get_video_task(task_id, model=None) -> dict
wait_video_task(task_id, *, poll_interval=None, timeout=None, model=None) -> dict
download_video(file_id, *, out=None, video_url=None) -> dict
synthesize_speech(text, **options) -> dict
list_voices() -> dict
transcribe(file, *, model=None, response_format="json", language=None,
           timestamp_level=None, stream=False, out=None) -> dict
generate_music(prompt, *, lyrics=None, audio_format="mp3") -> dict
generate_sound_effect(prompt) -> dict
search(query) -> dict
describe_image(image=None, prompt="Describe the image.", file_id=None) -> dict
get_quota() -> dict
upload_file(file_path, purpose="retrieval") -> dict
list_files() -> dict
delete_file(file_id) -> dict
```

`**options` 仅接受以下 snake_case 参数，不接受任意端点、client 或 trusted-local 开关。模型省略/空值沿用插件配置；其他默认值如下：

| 方法 | 可选参数（未标默认值的参数缺省为 None） |
|---|---|
| generate_image | model, n=1, aspect_ratio, resolution（或 area，二选一）, size, width, height, response_format="url", prompt_optimizer=True, aigc_watermark=False, subject_reference, seed |
| generate_video | model, first_frame_image, last_frame_image, subject_reference, callback_url, reference_images, reference_videos, reference_audios, duration, resolution, ratio |
| synthesize_speech | model, voice（配置默认或 English_expressive_narrator）, speed, volume, pitch, emotion, text_normalization=False, latex_read=False, audio_format="mp3", sample_rate=32000, bitrate=128000, channels=1, language, subtitles=False, pronunciation |

`search_images` 和 `reverse_search_image` 分别返回 Matrix 的检索结果列表和出处列表。反搜接受 HTTP(S) URL 或允许目录内的图片；本地图片检查扩展名后经 OSS 上传。`generate_music`（`mp3` / `wav`）和 `generate_sound_effect` 返回包含 `output_url` 的原始成功项，不下载音频。这四项需要 OAuth 登录，不依赖开放平台 Key；未登录时不会发起上传或计费请求。

Matrix 请求绑定发起时的登录。期间换号或登出，插件不会用其他账号继续本地图片的反搜，也不会用其他账号重试鉴权失败的请求。

图片和语音合成都不自动保存。普通文生图优先走 Matrix；在开放平台，H3 文生图使用 `/v1/images/generations`，编辑使用 `/v1/images/edits`。H3 结果的 `data.image_urls` 或 `data.image_base64` 保留成功项，`meta` 提供 `route`、`total_success`、`failed_items`、`usage` 和 `request_id`。请求超时、失败或部分成功都不重发。

`reference_images` 接受 1–16 个字符串（URL、图片 data URI、`mm_file://` 或允许目录内路径），顺序就是图号。省略表示不编辑，显式传 `[]` 或 `None` 会报错。`model` 或 `default_image_model` 必须为 `MiniMax-H3-Image` 或 `MiniMax-H3-Image-Highspeed`；未指定 H3 时不会自动换模型。`subject_ref` 和旧 `subject_reference` 仍支持 image-01，在 H3 下可作为单图简写；三种入口互斥。输出张数、尺寸和提示词增强的限制见[图片参数表](commands.md#mmx-image)。

视频创建只提交一次，返回含 `task_id` 的原始响应。查询和轮询 H3 任务时都传生成时的模型；成功后，`video_url` 是 `content.url` 的直链。`wait_video_task` 使用配置的轮询间隔和超时，不重新提交。`download_video("", video_url=...)` 下载 H3 直链，V1 使用 `file_id`；两者都返回 `{ok: True, file_path: ...}`。

搜索、视觉、音色、文件方法返回原始响应。`get_quota` 查询配置中的所有 Key，返回 `{"accounts": [{"index": 1, "data": 原始额度响应}, ...]}`，不返回 Key；失败不吞成空成功。同步业务保留原异常和上游错误码，不自动重试计费请求。

## 输入与输出边界

- 本地图片、音频、上传文件仅可读插件既有数据目录和配置允许的 AstrBot 临时目录，复用既有解析与符号链接约束；不把服务参数当作受信任聊天附件。
- 转写 `file` 不接受手写远端 URL；`out` 必须为插件数据目录内相对路径。字幕/详细 JSON/长文本缺省保存临时目录。结果为 `{ok, response_format, data, file_path?, warning?}`；保存失败保留文字，不重做请求。
- 视频 `out` 仅允许数据目录内相对文件路径，缺省随机命名保存临时目录。
- H3 支持单首帧、单尾帧或首尾帧，不支持角色参考。帧输入固定 `adaptive`，不能混用参考媒体。参考图、视频和音频分别传列表，最多 9 张、3 段和 3 段；参考视频/音频仅支持 URL 或 `mm_file://`。
- `resolution`、`duration`、`ratio` 和多模态参考仅用于 H3。区域能力、默认值及 Lite/NC 的参考比例见[视频参数表](commands.md#mmx-video)。
- 查询和轮询时，`model=None` 使用普通默认模型；如果首尾帧或角色参考的专属默认模型留空，生成请求不带模型，查询时传 `model=""` 走 V1。
- 调用文件方法的插件负责检查用户权限。原命令和工具的管理员限制不变。
