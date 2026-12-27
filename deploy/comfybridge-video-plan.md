# NAS 通过 ComfyBridge 生成视频的接入计划

**2026-12-27 · 调研完成，待实现。** 已核对 Pi 源码、安装版本、Bridge 服务端及 OpenMontage 选择器。从 NAS 容器只读查询了 `GET /api/v1/video/capabilities`，确认当前启用 Omni 和 DWD。未调用生成模型、提交任务、上传素材或改动运行配置。下文的工具名、配置和验收项属于拟实现方案。

## 接入决策

沿用[图片 Provider](comfybridge-image-plan.md) 的纯 Python 结构。增加一个 `ComfyBridgeVideo(BaseTool)`，工具名 `comfybridge_video`，Provider 为 `comfybridge`，能力为 `video_generation`。Omni 和 DWD 在工具内部按模型和输入组合选择工作流。Agent 继续使用 [video_selector](../tools/video/video_selector.py)、原有 pipeline、阶段技能、资产清单和 checkpoint。

```text
Mini 上的 Agent → SSH → NAS Docker → video_selector → comfybridge_video
  ├─ MCP     发现能力 → 提交 → 轮询 → 读取 MP4 回执
  ├─ HTTP    按请求键找回任务，按远端任务号下载 MP4
  └─ NAS     私有任务库与快照 → 校验 → 项目 assets/video/ → ToolResult
```

服务地址只取管理员配置。Bridge 管理 GPU、工作流和队列。NAS 不直接访问 ComfyUI，不安装 Pi、Node 视频插件或推理依赖，不增加常驻 worker。Backlot 仍在 `192.168.31.250:4750` 只读展示，保持现有 Breeze 和图片开关。

## Pi 实现对照

`pi-video-generation` 主工作树与安装版均为 0.3.0（`be65382`），插件配置指向现有 Bridge。服务端基线为 ComfyImageBridge 0.33.0（`5dae4dd`）。

| 已核对的实现 | 在 OpenMontage 中的取舍 |
| --- | --- |
| Pi [request.ts](https://github.com/hoholidayx/pi-video-generation/blob/be653828de4a63c3823bc214708714a312b08b47/src/request.ts) | 保留显式槽位、五种模式、图片转正和有序快照。仅接收当前项目内的原图路径，去掉 Pi 会话附件、Markdown 和任意主机路径解析。 |
| Pi [bridge.ts](https://github.com/hoholidayx/pi-video-generation/blob/be653828de4a63c3823bc214708714a312b08b47/src/bridge.ts) | 保留实时能力发现、模型约束、精确请求键查询、同源下载和长度及摘要校验。增加禁止重定向、代理隔离和本地媒体验证。 |
| Pi [tasks.ts](https://github.com/hoholidayx/pi-video-generation/blob/be653828de4a63c3823bc214708714a312b08b47/src/tasks.ts) 与 [测试](https://github.com/hoholidayx/pi-video-generation/blob/be653828de4a63c3823bc214708714a312b08b47/tests/tasks.test.ts) | 保留 SQLite 去重、提交前保存恢复点、核对工作流和版本、按阶段重试。将 Pi 会话与分支键换成项目和素材操作标识。 |
| Pi `index.ts`、`worker.ts`、`delivery.ts` | Pi 默认后台交付，并通过 `media_status` 查询。OpenMontage 的 `execute()` 有界等待，超时返回可续查信息。由 Agent 恢复，不移植会话通知、自动唤醒或消息投递。 |

协议依据见 Bridge [MCP 视频契约](https://github.com/hoholidayx/ComfyImageBridge/blob/5dae4dd9f95eab39c1ae981c270c90e7e61cac3b/docs/mcp.md#视频工具)、[原生任务契约](https://github.com/hoholidayx/ComfyImageBridge/blob/5dae4dd9f95eab39c1ae981c270c90e7e61cac3b/docs/native-jobs.md) 和 [MCP 路由实现](https://github.com/hoholidayx/ComfyImageBridge/blob/5dae4dd9f95eab39c1ae981c270c90e7e61cac3b/src/comfy_workflow_api/gateway/protocols/mcp_video.py)。

## 当前部署能力与输入映射

模型默认值为 `minimax-h3-omni`（8 步）。`minimax-h3-dwd`（2 步）须显式选择。每次新任务按实际 `models[model].modes` 校验下表。MCP 提交 Schema 是不同模型的参数并集，不能单独据此判断某模型支持的输入。

| OpenMontage 本地路径 | operation | Bridge 字段与模式 | Omni | DWD |
| --- | --- | --- | --- | --- |
| `reference_image_path` | `image_to_video` | `first_frame` | 支持 | 支持 |
| `last_image_path` | `image_to_video` | `last_frame` | 支持 | 支持 |
| 两者均给出 | `image_to_video` | 分别保留首尾槽，模式 `first_and_last` | 支持 | 支持 |
| 仅 `reference_image_paths` | `reference_to_video` | `reference_images`，模式 `references` | 1–9 张 | 拒绝 |
| 独立参考图加首帧、尾帧或两者 | `reference_to_video` | 三类槽位分别传入，模式 `mixed` | 总计最多 11 张 | 拒绝 |

- 单数路径固定表示首帧。即使独立参考图只有一张也使用复数数组。独立图用 `<Picture 1>`、`<Picture 2>` 按原顺序编号，首尾帧不占编号。允许同一张图出现在不同角色中。
- 当前帧引导工作流为 `h3-omni-hybrid-v1` 和 `h3-dwd-fl2va-v1`。Omni 独立参考和混合走 `h3-omni-multiref-hybrid-v1`。首次解析后冻结请求、模型和预期工作流。
- 至少需要一张图片。当前部署没有启用音视频参考和局部重拍。首版拒绝纯文生视频、参考音视频、视频编辑、原始工作流、远程 URL、未支持的 seed 和任何冲突参数。不得静默换模型、丢参考图或改成静态图片。
- 两个模型默认生成 32 kHz 立体声音轨。仅 DWD 支持 `generate_audio=false`。Omni 的普通路线省略该字段，显式要求静音时在本地拒绝。音轨有无与音轨内容分开验收，保留原片，不在 Provider 内自动混入 Breeze 旁白或删除声音。

### 参数与时间线

| 参数 | 计划处理 |
| --- | --- |
| `prompt` | 非空，最多 8000 字符。描述动作、镜头、场景和声音，明确各参考图的角色。 |
| `duration`、`frames` | 二选一。兼容选择器现有数字字符串秒数并转为数值。秒数大于 0 且最多 10，帧数为 1–240 的整数。都省略时默认 124 帧。 |
| `aspect_ratio`、`resolution` | 两者省略时按首帧、尾帧、首张独立图的优先顺序推断。16:9、9:16、1:1 默认分别为 864×486、486×864、480×480。显式宽高优先，若同时给出不相容画幅则报错。单边至少 32，成片每帧最多 921,600 像素。 |
| `sound`、`generate_audio` | 兼容现有 `sound=on/off` 与新增布尔参数，冲突时拒绝。核对受理值和实际音轨。 |
| 输入大小 | 仅项目内静态 PNG、JPEG、WebP，校正方向后转 PNG。按槽位计入 36 MiB 合计上限，每边最多 8192，单图最多 3200 万像素，含 Base64 的 HTTP 请求体最多 48 MiB。不要直接套用图片任务的 32 MiB 合计上限。 |

服务按 24 fps 将请求帧数向上对齐到 `5 + 17k`。5 秒请求 120 帧，交付 124 帧（约 5.167 秒）。10 秒请求 240 帧，交付 243 帧（10.125 秒）。保留原片，资产清单记录请求与实测时长，剪辑阶段再决定裁切。分开记录 `requested_resolution`、`render_resolution` 和 `actual_resolution`。例如 720×1280 可在内部用 736×1280 渲染。输入图超过建议像素、预计超过 600 秒或缺少估时数据属于提示，保留 warnings，不能当成拒绝理由或自动降清晰度。

## 纯 Python 实施顺序

1. **拆出共享传输层。** 从 [client.py](../tools/_comfybridge/client.py) 提取初始化、JSON-RPC ID 校验、分页 `tools/list`、超时和局域网端点约束。保持图片专属工具白名单和原有关闭语义。新增视频白名单及独立开关，关闭时只允许工具清单与只读 HTTP 能力查询。开启后优先使用 `video_capabilities`，仅在清单缺少该工具时兼容同源 HTTP 能力接口。已提供的能力查询报错时停止，禁止猜测。
2. **增加视频参数和媒体处理。** 在 `tools/_comfybridge/video.py` 中按输入槽位和实时能力解析。复用 [media.py](../tools/_comfybridge/media.py) 的项目边界、安全文件访问和摘要逻辑。参数化视频的大小预算，保留图片限制。新增流式 MP4 下载及校验，避免把整段视频读入内存。
3. **实现视频任务恢复。** 在 `tools/_comfybridge/video_jobs.py` 中持久化双 ID、原始输入、规范化参数、槽位快照摘要和各阶段回执。复用 [图片任务](../tools/_comfybridge/jobs.py) 的排他锁与持久化经验，独立维护视频状态转换。视频并发先设为 1，GPU 调度仍交给 Bridge。
4. **接入注册表和选择器。** 新增 `tools/video/comfybridge_video.py`，声明 `image_to_video`、`reference_to_video`、模型枚举及断点恢复。在 `video_selector` 补齐 `frames`、`generate_audio`、`poll_timeout`。当前默认推断只识别首帧，固定路由下要覆盖单尾帧、独立参考和混合模式，显式 operation 与素材冲突时拒绝。排名和执行使用同一规则。
5. **限制 NAS 路由。** 新增 `OPENMONTAGE_VIDEO_TOOL`，约束候选、排名、估价、耗时和两种 fallback 列表，禁止回退到图库、云端、原始 ComfyUI 或 `image_selector`。不声明 `image_url`，测试确认不会调用 `upload_image_fal`。未设置固定路由时保留上游行为。新增 `comfybridge-video` 专属技能，并更新视频使用指南。
6. **仅在 NAS 发布。** 更新 [Compose 覆盖文件](compose.providers.yaml) 和[只读检查](check_comfybridge.py)，保留图片、Breeze 与现有挂载。代码在 NAS 独立检出构建。备份镜像标签与覆盖文件，先跑断网模拟测试，再以关闭生成的配置做能力检查。回滚恢复上版镜像和配置，保留状态、输入快照及项目成片。

## 异步恢复和 MP4 交付

**视频必须分别保存客户端 `request_id` 和远端 `task_id`。** 图片客户端现有的 ID 相等检查只适用于图片。视频受理后 Bridge 独立生成 UUID。远端任务号只从匹配回执中取得。

| 阶段 | 行为与恢复条件 |
| --- | --- |
| 准备 | 按项目和 `external_task_id` 去重，缺省使用输出路径。同标识不同参数报冲突。将随机 UUID 作为 Bridge 全局幂等键，提交前保存端点、模型、预期工作流、参数及有序快照。 |
| 提交 | 发送前持久化 `recover`，再调用 `video_submit`。核对工作流并保存远端任务号和版本，后续回执必须一致。明确拒绝与传输中断分开处理。 |
| 丢失回执 | 仅按原 UUID 查询 `GET /api/v1/jobs?request_key=<request_id>`。唯一匹配时绑定原任务。成功查询且明确零条时，才可有限退避并用原键、原参数和原快照重放。多条、冲突或查询失败时不重提。 |
| 轮询 | 按远端 ID 调用 `video_status`，遵循 `poll_after_seconds`，区分排队、运行、任务 ETA 和阶段 ETA。失败、取消、过期及 `inspect` 停止自动重试。等待超时返回未成功的 ToolResult 和恢复信息，原调用续查。 |
| 取件 | 仅在完成后调用 `video_result` 获取元数据。校验任务号、`video/mp4`、字节数、SHA-256 和唯一合法相对路径 `/api/v1/jobs/<task_id>/result`。只从配置的原始主机 GET，禁止重定向、环境代理和任意下载地址。 |
| 发布 | 同目录临时文件流式计算长度和 SHA-256。用 ffprobe 核对视频流、分辨率、帧率、实际帧数、时长与音轨，用 FFmpeg 检查解码。校验后原子发布，禁止覆盖冲突文件。下载中断或磁盘满只恢复取件，发布后崩溃先核对现有文件。 |

成功时 `artifacts[0]` 指向 `$OPENMONTAGE_PROJECTS_DIR/<项目>/assets/video/<镜头>.mp4`。原生 `ToolResult` 返回模型、耗时、零云端费用，`data` 记录双 ID、工作流与版本、素材角色、实际帧数、画幅、音轨、大小、摘要、计时及提示。仅返回必要字段，禁止把 Base64、私有快照路径或原始响应写到看板。Agent 在校验和审核后更新资产清单与阶段 checkpoint。

## 拟议配置和验收边界

以下是计划值，当前 Compose 尚未添加视频配置。复用现有局域网端点和私有数据挂载，建议在 `/data/comfybridge/video/` 下独立保存 `tasks.sqlite`、锁与 `inputs/<request_id>/`。

```dotenv
OPENMONTAGE_VIDEO_TOOL=comfybridge_video
COMFYBRIDGE_VIDEO_ENABLED=0
COMFYBRIDGE_VIDEO_MODEL=minimax-h3-omni
COMFYBRIDGE_VIDEO_CONCURRENCY=1
```

- **离线验收**　模拟 MCP 和原生 HTTP，覆盖五种素材组合、重复图与顺序、DWD 静音、无效参数、时间对齐、禁止外传、能力变化和双 ID 不同。用合成 MP4 覆盖摘要不符、错误路径、音轨缺失、断线、重启、重复提交和写盘恢复。回归图片与 TTS。
- **NAS 无生成验收**　断网容器跨进程恢复、数据盘原子写入、注册表及选择器固定路由、Backlot 健康和只读能力探测。验证视频关闭时不会调用提交、状态或取片工具，图片开关仍关闭。
- **真实验收留待明确授权**　先用合成首帧试一条短片，核对实际帧格、声音、成片和 Backlot 播放。再按授权范围验证尾帧、双帧、独立及混合参考、DWD 静音和中断恢复，记录排队与执行耗时、NAS 资源及实际媒体属性。
