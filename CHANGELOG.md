<!-- 更新日志只记录插件用户最终可见的功能变化和插件运行行为变化；仓库整理、开发工具、测试、文档与 CI 等内部改动不记录，未发布版本的中间开发过程和阶段性修复不单独记录，按最终交付的插件用户可见行为归纳。 -->

## 0.9.0 - 2027-01-02

- MiniMax Code、Matrix 工具和账号接口切换到官方 `code.minimax.cn` / `code.minimax.io` 通道；登录令牌在查询模型、调用工具和访问账号接口时按需刷新，遇到 401 或 403 时刷新并重试一次。
- MiniMax Code 提供商源优先读取当前登录账号在对应地区可用的模型目录，账号目录中的新模型（包括 `MiniMax-Internal-Model`）可以直接出现在模型列表；账号目录鉴权失败时匿名重试，离线时继续使用缓存或内置目录。
- 新增管理员专用的托管网站管理工具：查看网站和主、副域名，检查、绑定、切换和解绑自定义域名，修改网站名称，查询访问流量，以及取消发布和重新发布网站。功能只接受 MiniMax Code 登录授权。

## 0.8.1 - 2026-12-14

- MiniMax Code 新增 `DeepSeek-Flash` 模型，自动创建提供商源时补充该模型条目，默认上下文为 400,000；工作台推理档位对 `DeepSeek-Flash` 生效，并按当前地区公开目录的推荐档位解析。
- 模型目录过滤 `enabled: false` 的模型；目录中的模型全部停用时返回空列表，不再回退到离线模型列表。
- 修复国内站额度查询端点识别：支持 `minimax.cn` 主机，并避免把代理域名误判为国内站。
- 修复提供商源配置保存失败后，新增模型条目不会在下次同步重试保存的问题。

## 0.8.0 - 2026-12-11

- 插件最低支持 AstrBot 4.30.4。临时目录不可用时会报错，不再改用系统临时目录；旧工作台卸载时不会移除新实例接管的路由。
- 插件间调用迁移到 AstrBot 原生 `minimax` 服务，新增搜图、以图搜图、音乐和音效生成；卸载后旧句柄失效。
- 聊天中的生图、音乐、音效和视频生成默认由 AstrBot 在后台执行；`mmx_video_task_wait` 可等待并下载已有视频，`noWait=true` 只提交并返回远端编号和模型。停止等待或卸载插件不会撤回 MiniMax 远端任务。
- `/mmx music` 和 `/mmx video` 默认先确认，生成结果或错误直接发回原会话，不唤醒 AI。`/mmx video --no-wait`（或 `--async`）仍只返回远端任务信息。
- 并发生成的音频分别保存。卸载时会等待媒体调用、签到、额度刷新和工作台授权轮询退出，登出后旧授权不会恢复登录。

## 0.7.8 - 2026-12-06

- MiniMax Code 新增 `MiniMax-M4`，默认上下文为 400,000。工作台可以调整推理档位，选择 `default` 时跟随当前地区的模型目录。
- H3 视频按地区支持的型号生成和查询，提交前检查分辨率、时长和参考媒体；H3 Max 支持 480P、768P 和 5–15 秒。
- 两个 H3 图片模型都支持用 1–16 张参考图编辑图片。自定义宽高和 `--resolution` 不能同时使用；Windows 可读取允许目录内的 `file:///` 图片路径。
- 套餐额度区分五小时不限量、周额度耗尽和模型不在套餐内；使用多个 Key 时，H3 图片和视频分别按各自的额度选 Key。

## 0.7.7 - 2026-12-03

- 市场展示补充提供商适配器分类、能力标签、项目链接和贡献者信息。
- MCode 工作台增加独立页面声明。

## 0.7.6 - 2026-11-21

- 工作台用量与积分展示升级：侧栏展示可用总积分、订阅/赠送积分拆分及 7 天内到期提醒，并新增「全部积分明细」弹窗，支持按类型与状态筛选、按到期时间或余额排序及关键词搜索；积分明细改为自动分页拉取完整记录，同步优化模型余量额度窗口与大额数字的展示格式。
- 工作台每日签到弹窗与全周期展示：侧栏签到卡片展示完整 7 天周期迷你进度，点击可打开签到弹窗查看本周期每日签到状态、可领积分与额外加成奖励，并支持在工作台直接领取当日签到积分。
- 工作台新增「插件日志」控制台：移除原无后端的 Team Plan 页面，改为仅捕获本插件运行日志与本插件自身 HTTP 请求明细（自动脱敏鉴权头）的实时日志面板；支持在不修改插件配置的情况下在线调节日志与 HTTP 捕获开关、临时日志级别（含 `DEBUG`）、请求头/Body 预览开关及缓冲上限，并提供居中自适应搜索框与多维筛选。
- 多模态试验台 AI 音乐与音效记录持久化及输入框体验优化：生成的音乐与音效自动落盘持久化，并在右侧提供可折叠的历史记录列表，支持筛选、试听、复用参数、置入画布、下载与删除；歌词及画布批注输入框支持本地记住上次拖拽调整的高度，并约束最大尺寸防止底部按钮与内容溢出容器。
- 工作台 Claude 风格主题与交互美化：深浅色外观自动跟随宿主与系统偏好（移除插件内独立的手动主题切换），各弹窗统一仅保留右上角关闭按钮，多模态试验台子标签栏居中显示，并为页面导航与分段标签切换加入滑动与过渡动效。

## 0.7.5 - 2026-11-11

- 图片生成支持 MiniMax-H3-Image 双路由：已登录 MiniMax Code 时自动走桌面网关（服务端按桌面端配置使用 H3 Image，消耗账号图片额度），`--resolution 1K/2K/4K` 选择输出规格。
- API Key 模式也能用 H3：把 `default_image_model` 设为 `MiniMax-H3-Image`（或高速版 `MiniMax-H3-Image-Highspeed`），或 `/mmx image --model` 指定，即走开放平台 H3 文生图（`/v1/images/generations`），`--resolution` 映射为 H3 的 `area` 同样生效。
- 路由在提交请求前一次性决定，不自动换路重试：显式 `--model`、自定义宽高、加水印或关闭提示词优化固定走开放平台；`seed` 与 `--subject-ref` 参考图仅 image-01 系列支持，H3 模型上传入会直接报错；H3 关闭提示词优化时必须同时指定比例或尺寸（服务端约束）。
- 生成结果附带 `meta` 元数据（路由、成功/失败计数、usage、request_id），多张部分失败时仍会发送成功的图片并在日志记录失败明细。
- 套餐余量接口对齐桌面端 3.1.14：查询附带 `business=Agent&device_platform=desktop`。

## 0.7.4 - 2026-11-05

- 为logger导入添加测试桩

## 0.7.3 - 2026-11-05

- 修复插件重载后 MiniMax Code 供应商实例失效（残留旧实例读到空令牌而 401）：重载或重新登录时自动终止旧模块实例并按当前配置恢复，覆盖手动创建的源与自定义模型 ID；`auto_create_provider_source` 只控制配置写入，关闭后实例恢复同样生效；冷启动仍由 AstrBot 原生加载，不重复创建。
- MiniMax Code 请求参数对齐桌面端 3.1.6：`thinking_effort` 对 MiniMax-M3.1-Flash 实际生效（发送 `output_config.effort`，默认 `default`，不再发送 `thinking`）；旧配置 `custom_extra_body` 的 `reasoning_effort` 自动映射为同档位，显式 `output_config.effort` 优先；MiniMax-M3 默认发送思考开启（`adaptive`），显式 `disabled` 可关闭，档位对 M3 不生效。
- 实例终止与恢复过程记录关键日志（注销适配器、终止/加载实例数、失败原因），不输出令牌。
- 修复 `anth_thinking_config` 与 `custom_extra_body` 显式参数并用时显式字段丢失：native thinking/effort 仍最高优先，其余显式 `output_config` 键照常发送；显式推理档位非法时告警并按 `default` 发送（不向低优先级滑落）。
- 补齐实例恢复边界：提供商源被禁用时其模型不再补加载；上次加载失败后的零实例重载也会自动恢复；provider 配置非列表时告警跳过恢复，不再报错。

## 0.7.2 - 2026-11-03

- MiniMax Code 请求区域改为实时跟随 `/mmx login` 的登录区域：手动新增的提供商源不再固定走国内站，切换区域无需重载；提供商源不再写入 `region`，旧配置中的该字段被忽略；未登录时兜底国内站。
- 同 ID 且类型为 `minimax_code` 的手动创建提供商源视为用户自管，不再误报冲突、不被接管。
- 新增配置项 `auto_create_provider_source`（默认开启）：关闭后不自动创建提供商源与默认模型，需在 WebUI「新增供应商」手动添加；`/mmx login` 提示随状态变化。
- 修复运行时回退 Provider 注销时清空模块级令牌来源，导致配置模式实例失去令牌的问题。
- 未配置 `api_key` 时，`/mmx login`（及工作台扫码登录）成功后自动从账号接口获取开放平台 API Key 并保存到插件数据目录的 `open_api_key.json`：图片、视频、语音、转写、搜索、看图、文件、额度无需再手动填写；请求区域跟随登录区域，重新登录会刷新，`/mmx logout` 会删除；已配置的 `api_key` 仍然优先。
- 文档：README 面向新手重写（新增快速开始、准备事项与安全说明），部分技术细节（安全规则、内部机制）移至 `docs/development.md`，补全项目结构，`_conf_schema.json` 的说明文字改为通俗表述并按功能分组；修正配置表中 `region` 默认值（实为 `cn`）、`api_key` 类型（列表）及缺失的 `auto_create_provider_source`，补充 `/mmx video` 的 `--duration`、`--ratio` 参数。
- 修复 `image`/`video`/`search`/`vision`/`file`/`speech`/`quota` 子指令只收到首个词、丢弃后续参数的问题（如 `--aspect-ratio`、`--file`、`page 2`、多词查询与提示词），改为从消息原文取子指令后的完整文本；裸指令不再把子指令名当作参数。
- 多 Key 的额度感知真正接线：后台每 5 分钟刷新各 Key 的模型额度，按目标模型剩余额度优先选 Key，额度未知时轮流；请求遇额度不足或鉴权失败会回写 Key 池并停用对应 Key。配置的 Key 与登录获取的 Key 去重后合并进同一个池，`/mmx quota` 额外显示停用原因。

## 0.7.1 - 2026-10-24

- 修复 MiniMax Code 对话 401：出站请求按白名单重建，过滤 AstrBot 与 SDK 遥测头，仅发送 Authorization、MiniMaxAgent 与 X-Mavis 头。
- MiniMax Code 会话按 AstrBot `conversation_id` 稳定转写为 Mavis 会话 ID，token 刷新不变；无对话请求请求级隔离，同一 401 重试内保持稳定。
- 登录态新增持久化 login epoch：token 刷新继承，换账号或换区域后由插件后端替换并关闭旧运行时供应商实例。
- 支持普通与流式调用的位置 `session_id` 参数。
- README 音乐/音效接口说明改为提示样式。

## 0.7.0 - 2026-10-21

- 新增 MiniMax 账号 OAuth 登录（设备授权 + PKCE），令牌自动刷新，`/mmx login` / `/mmx logout` 管理登录态。
- 接入 Matrix MCP：搜图、以图搜图、AI 音乐与音效生成及对应指令，优先 OAuth、可回退 API Key；媒体支持 Base64 内联与 OSS 直传，下载限定 AstrBot 临时目录。
- 新增 MiniMax Code 账户能力：`/mmx signin` 领取每日签到积分，`/mmx usage` 查看积分、套餐余量与签到进度，`auto_signin` 可开启自动签到。
- 新增 MiniMax Code LLM 提供商源 `mmx_minimax_code`：默认 MiniMax-M3.1-Flash / MiniMax-M3，支持自定义模型与云端模型目录，可在 WebUI「模型供应商」管理，对话走官方通道并消耗订阅额度/签到积分。
- 新增 MCode 工作台：无限画布、多模态试验台、配额与账户面板、OAuth 登录和终端事件流，后端通过 18 条 Web API 提供真实数据，支持推理强度档位。
- 画布按会话落盘、操作幂等，支持图片批注与按节点视觉分析，文件访问限制在白名单目录。
- 工作台输入持久化，在线仅展示真实结果，完善空态与移动端布局。

## 0.6.0 - 2026-10-15

- 对齐 mmx-cli 1.0.28：上游已公告关闭音乐生成并下线服务端接口，本版本彻底移除音乐生成与翻唱。
- 移除 `mmx_generate_music`、`mmx_music_cover`、`mmx_background_task_get` 工具及 `/mmx music` 指令；删除 `default_music_model`、`default_music_cover_model` 配置项。
- 移除仅为音乐后台任务服务的任务注册表与音频结果调度模块；SDK 同步移除 `submit_music`、`submit_music_cover`、`get_task`、`list_tasks`、`wait_task`，能力清单去掉 `music.generate`、`music.cover`、`media.tasks`。
- 生成媒体本地优先（修复 #12）：`mmx_generate_image` 生成后自动下载到 AstrBot 临时目录，结果新增 `file_paths`，工具描述提示模型发图必须使用本地路径；下载失败才回退 `image_urls`。
- `mmx_generate_video` 同步等待完成后同样先下载到本地并返回 `file_path`，失败才回退 `video_url`/`file_id`；`/mmx video` 指令下载失败时回退发送 V2 远程链接。

## 0.5.2 - 2026-09-23

- 修复音频保存阻塞事件循环：`SpeechAPI.save`、`MusicAPI.save` 的 URL 回退下载改为 `httpx.AsyncClient` 异步实现，全部调用点改为 `await`。

## 0.5.1 - 2026-09-21

- 修正 `mmx/vision_input.py` 日志记录：改用 `astrbot.api` 提供的 logger，不再使用内置 `logging` 模块。

## 0.5.0 - 2026-09-20

- 同步 mmx-cli 1.0.26：新增 `mmx_speech_transcribe`、`/mmx speech transcribe`（别名 `recognize`）及 `default_transcription_model` 配置。
- 转写支持 JSON、说话人与时间戳、SRT/WebVTT 和 SSE 汇总；限制音频大小与本地路径，流异常或中断不返回成功，保存失败保留结果。
- 转写附件拒绝 HTTP 重定向；无法安全解析旧版附件组件时明确提示，不回退到无大小限制的下载。
- 修复默认音色配置未初始化、未传入 LLM 工具的问题。
- 修正额度计数语义、套餐不可用状态、周额度加成和多 Key 汇总；按实际周期展示额度，倒计时支持秒。
- 补齐输入/输出审核及 ASR 大小限制错误分类，新增回归测试与 CI 测试配置。

## 0.4.0 - 2026-09-10

- 对齐 mmx-cli 1.0.25（与官方 1.0.16/1.0.19/1.0.25 包逐一比对打包源码确认）：
- 文件上传端点由 `/v1/files` 修正为 `/v1/files/upload`（CLI 自 1.0.19 起变更）。
- 额度查询主端点由 `/v1/api/openplatform/coding_plan/remains` 调整为 `/v1/token_plan/remains`（CLI 自 1.0.19 起变更），openplatform 与 www 子域路径降级为回退。
- 新增账户余额分支：`sk-api-` 开头的 Key 自动走 `/account/query_balance`，`/mmx quota` 与 `mmx_check_quota` 展示可用余额/现金/代金券/信用额度/欠费；此类 Key 不参与按模型额度汇总。
- 语音 `pronunciation` 改发 CLI 1.0.19+ 的 `{"tone": ["文本/(读音)"]}` 格式（字符串原样透传，旧 {text, tone} 字典输入自动转换）。
- 语音合成新增 `emotion`、`text_normalization`、`latex_read` 参数（LLM 工具与 `/mmx speech` 同步支持），请求体显式携带 `output_format: hex`。
- 新增 `default_speech_voice` 配置项（默认 `English_expressive_narrator`），LLM 工具与 `/mmx speech` 的 `voice` 缺省时读取。
- `mmx_speech_voices` 每个音色条目新增 `gender` 字段（male/female/unknown，按 voice_id 与名称推断），并新增 `gender` 过滤参数，便于 AI 区分男声/女声。
- `mmx_file_upload` 与 `FileAPI.upload` 的 `purpose` 默认值统一为 `retrieval`。
- 说明：mmx-cli 1.0.25 已整体移除音乐生成/翻唱命令，插件仍直连服务端 `/v1/music_generation`，功能保留但上游已弃用，后续服务端可能关闭。
- `MiniMaxClient` 新增公开 `api_key` 属性，`main.py` 不再访问私有成员。
## 0.3.0 - 2026-08-18

- 同步 mmx-cli 1.0.19：音乐生成默认模型升级为 `music-3.0`，有效模型新增 `music-3.0`、`music-2.6-free`；音乐翻唱新增 `music-cover-free` 模型。
- 音乐生成 `instrumental` 模式自动追加 `Style: instrumental, no vocals, pure music`（对齐 CLI buildPrompt）。
- 视频生成新增 MiniMax-H3（Video Generation V2）支持：设 `model=MiniMax-H3` 启用 2K 生成，支持 `duration`（4-15 秒）、`ratio`（adaptive/21:9/16:9/4:3/1:1/3:4/9:16）、`referenceImages`（≤9）、`referenceVideos`（≤3）、`referenceAudios`（≤3，需配合参考图/视频）。
- `mmx_video_task_get` 新增 `model` 参数，V2 任务设为 `MiniMax-H3` 走 V2 查询端点；`mmx_generate_video` 同步等待按模型路由 V1/V2 轮询。
- `/mmx video` 直接指令支持 `--duration`、`--ratio` 与 `--model MiniMax-H3`。

## 0.2.7 - 2026-08-15

- 修复 LLM 工具无法读取 AstrBot 临时目录图片的问题：`mmx_describe_image`、`mmx_generate_image` 的 `subjectRef`、`mmx_generate_video` 的首尾帧/角色图现在允许读取 AstrBot 临时目录（聊天图片下载位置）内的文件，其余本地路径仍被拒绝。
- 生成的媒体文件（图片、视频、音乐、翻唱、语音）改为保存到 AstrBot 临时目录作为缓存，由 AstrBot 统一管理，无需自行清理；仅用户显式指定的持久化输出（`mmx_video_download` 的 `out`）仍写入插件数据目录。
- `mmx_file_upload` 与 `/mmx file upload` 允许读取 AstrBot 临时目录内的文件，生成结果可直接再上传。
- 修复 review 发现的回归：`mmx_music_cover` 的 `audioFile` 与 `/mmx music cover --audio-file` 可读取临时目录内已生成的音频；直接指令中手写的图片/音频路径（`--subject-ref`、视频首尾帧/角色图、`--audio-file`）同样放行 AstrBot 临时目录。
- 新增 `allow_astrbot_temp_dir` 配置项（默认开启）：关闭后 LLM 工具与直接指令不再放行 AstrBot 临时目录读取，供需要收紧信任面的宿主使用。
- 修复 `mmx_music_cover` 选择 wav/pcm 格式时保存文件扩展名仍为 `.mp3` 的问题。
- 修复裸文件名（不含目录）只在插件数据目录查找、不回退到 AstrBot 临时目录的问题：路径解析现在在所有允许的根目录中优先选择真实存在的文件（`mmx/utils.py` 的 `resolve_existing_data_path`），`mmx_file_upload` 与 `/mmx file upload` 同步生效。

## 0.2.6 - 2026-06-04

- 文件管理入口收紧为管理员可用：`/mmx file upload|list|delete` 与 `mmx_file_upload/list/delete` 均会拒绝非管理员调用。
- 收紧本地媒体路径：LLM 工具与直接指令中手写的图片/音频路径仅允许读取插件数据目录内文件，避免通过 `subjectRef`、视频首尾帧/角色图、视觉理解或翻唱 `audioFile` 读取任意宿主文件。
- 收紧视频下载路径：`mmx_video_download` 的 `out` 仅允许写入插件数据目录内，拒绝绝对路径和 `..` 穿越。

## 0.2.5 - 2026-06-03

- 同步本地 `mmx-cli@1.0.16` 的 Token Plan 额度查询逻辑，优先使用 `/v1/api/openplatform/coding_plan/remains`，并保留旧端点回退。
- 额度展示区分普通模型与视频额度：普通模型显示已用百分比，视频额度显示已用/剩余（上限），当前周期文案改为五小时额度，有限额度附带重置倒计时；无限额度直接显示 `∞`，有明确计数字段时优先按计数字段计算百分比。`/mmx quota` 多 Key 默认逐 Key 分页展示，每页最多 3 个，新增 `/mmx quota page <页码>` 翻页；LLM 工具继续返回合并额度并提示 Key 数量。
- 音乐生成默认模型更新为 `music-2.6`，显式 `model` 参数有效值同步为 `music-2.6`、`music-2.5+`、`music-2.5`。
- 音乐翻唱默认模型更新为 `music-cover`，显式 `model` 参数有效值同步为 `music-cover`。
- `/mmx speech` 与 `mmx_speech_synthesize` 新增 `pronunciation` 支持，自动转换为 MiniMax `pronunciation_dict`。
- 新增 `mmx_file_upload`、`mmx_file_list`、`mmx_file_delete` LLM 工具，以及 `/mmx file upload|list|delete` 直接指令。
- 文件上传改为复用共享 `MiniMaxClient` 鉴权与多 Key 选择；LLM 文件上传限制在插件数据目录内，避免任意宿主文件读取风险。

## 0.2.4 - 2026-06-01

- 补齐 `/mmx image`、`/mmx video`、`/mmx speech` 直接指令的常用本地 `mmx` CLI 参数。
- `mmx_generate_image` 新增 `aigcWatermark` 与 `responseFormat`，并支持 `type=character,image=...` 形式的 `subjectRef`。
- `mmx_speech_synthesize` 新增 `sampleRate`、`bitrate`、`channels`、`subtitles` 参数。
- `mmx_music_cover` 新增 `model`、`lyricsFile`、`format`、`sampleRate`、`bitrate`、`channel` 参数，并补 `/mmx music cover` 直接指令。
- 图片、视频与翻唱直接指令支持从当前消息或引用消息中解析图片/音频附件。
- 图片、视频、语音、音乐与翻唱默认模型统一读取插件配置，不在代码里硬编码模型默认值。

## 0.2.3 - 2026-06-01

- 补齐 `/mmx music` 直接指令参数，对齐本地 `mmx music generate` 的 `--lyrics`、`--lyrics-optimizer`、`--instrumental` 以及风格/音频控制参数。
- `mmx_generate_music` 新增 `aigcWatermark` 参数，并透传为 MiniMax 请求中的 `aigc_watermark`。

## 0.2.2 - 2026-06-01

- 兼容 AstrBot v4.25.x 中 `ToolExecResult` 变为联合类型别名的行为，LLM 工具统一返回普通 JSON 字符串，修复 `'types.UnionType' object is not callable`。
- 新增 `mmx_background_task_get` 统一后台任务查询工具，`mmx_generate_music` 与 `mmx_music_cover` 会返回插件内部 `task_id`、`query_tool`、`max_wait_seconds` 和 `poll_after_seconds`，避免 AI 通过 sleep 或读日志猜测任务状态。
- 音乐生成与翻唱结果不再返回 MiniMax 原始 `audio` hex 或 `raw_data`，改为保存到插件数据目录并仅返回 `file_path` 或 `audio_url`。
- 音乐生成与翻唱改为插件后台任务，避免长时间生成（可能数分钟）阻塞对话或触发工具超时。

## 0.2.1 - 2026-05-30

- 修复 `mmx_describe_image` 工具声明中使用 `oneOf` 导致部分 OpenAI 兼容层转发 Gemini 时请求 400 的问题。
- 统一 LLM 工具参数 Schema 为更保守的跨 provider 公共子集，移除工具声明中的 `default` 与空 `required`，复杂互斥校验保留在 Python `call()` 运行时执行。
- 新增工具 Schema 单元测试，防止后续重新引入 `oneOf`、`default`、空 `required` 或未声明 required 字段。

## 0.2.0 - 2026-05-22

- **新增语音合成 (TTS) 工具**：
  - `mmx_speech_synthesize`：将文本合成语音，支持 30+ 种系统音色与语速/音量/音高微调，生成并直接返回本地音频文件。
  - `mmx_speech_voices`：查询并列出 MiniMax TTS 当前支持的可用音色列表。
- **新增视频生成异步查询与下载工具**：
  - `mmx_video_task_get`：查询视频生成任务状态与进度，防止长时间生成超时导致的失败。
  - `mmx_video_download`：通过任务或文件 ID 下载已生成的视频到本地。
- **新增音乐翻唱工具**：
  - `mmx_music_cover`：基于参考音频（支持 URL 或本地文件路径）以及风格描述生成翻唱。
- **新增 `/mmx speech` 快捷命令**：用户可以通过命令快捷进行语音合成并由机器人直接发送语音消息。
- **官方 `mmx` CLI 参数对齐**：
  - 全面采用官方一致的 camelCase 风格参数，移除冗余别名（不再向下兼容旧别名）：
    - 图片生成：使用 `aspectRatio`, `promptOptimizer`, `subjectRef`, `seed`, `width`, `height`, `model`。
    - 视频生成：使用 `firstFrame`, `lastFrame`, `subjectImage`, `noWait`，支持首尾帧模式与角色一致性模式下自动匹配 `Hailuo-02` 和 `S2V-01` 模型。
    - 音乐生成：使用 `instrumental`, `lyricsOptimizer`, `bpm`, `avoid`, `useCase`, `structure`, `references`, `extra` 等精细控制参数。
    - 联网搜索：主参数改为 `q`。
    - 视觉理解：主参数改为 `image`，并支持指定 `fileId`。
- **引入智能错误提示系统**：
  - 当工具调用遇到参数缺失、选项冲突（如歌词与纯乐器冲突）或校验失败时，不抛出异常，而是返回结构化的 JSON 错误信息，内含 `hint`（AI 纠正建议，引导 LLM 自动纠正参数重新调用）、`example`（正确传参示例）和 `docs` 官方文档链接。

## 0.1.2 - 2026-05-20

- 修复 MiniMax 客户端对完整 API URL 重复拼接 `base_url` 的问题，解决除额度查询外的接口可能报 `Name or service not known` 的错误。
- 优化 `/mmx vision` 的 QQ 图片处理，当前消息和引用图片会优先解析并落地为本地临时文件，再提交给 MiniMax 视觉接口。
- 优化 `/mmx vision` 和 `/mmx search` 的直接指令输出，避免把 API 原始 JSON 或 HTML 片段原样发送到聊天。
- 优化 `/mmx image`、`/mmx video` 和 `/mmx music` 的直接指令输出，生成成功后优先只发送媒体文件，不再同时暴露临时链接、`file_id` 或本地保存路径。
- 兼容 AstrBot v4.24.5 的 FunctionTool 调用方式，将工具处理入口更新为 `call()`，修复 `Tool must have a valid handler or override 'run' method`。
- 补充 `file://`、`base64://` 和 `data:image/...` 图片输入兼容，降低外链不可访问时的失败概率。

## 0.1.1 - 2026-05-19

- 修复 `/mmx vision` 在 QQ 场景下优先依赖图片外链导致的解析失败问题，改为优先使用 AstrBot 图片组件转换出的本地文件路径。
- 修复 `/mmx vision` 只能读取当前消息图片、无法读取引用消息图片的问题，现已兼容当前消息带图和引用图片两种输入方式。
- 同步更新 README 中 `vision` 指令说明，避免文档与实际行为不一致。
