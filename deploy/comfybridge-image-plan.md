# NAS 通过 ComfyBridge 生成与编辑图片

**状态（2026-12-27）**　已部署在 NAS，当前仅允许发现能力。生产环境的 `COMFYBRIDGE_IMAGE_ENABLED=0`，注册表将 Provider 标记为 `degraded`，客户端禁止 `tools/call`。已验证 MCP 初始化和 `tools/list`。没有向真实 Bridge 提交任务、上传参考图或启动推理。GPU、权重、姿态节点及实际画面效果尚待授权后验收。

## 接入位置

```text
Mini 上的 Agent → SSH → NAS 上的 docker compose exec -T backlot
  → OpenMontage Tool Registry → image_selector → comfybridge_image
  → 局域网 MCP → ComfyBridge → ComfyUI / GPU
  → NAS 校验并保存项目 PNG → ToolResult → Agent 更新资产清单与 checkpoint
```

OpenMontage 沿用 [Agent Guide](../AGENT_GUIDE.md)、pipeline、阶段技能和人工审核。Bridge 管理工作流、GPU 排队与按需启动。NAS 只跟踪自己提交的任务，不直接操作 ComfyUI。Backlot 在 `192.168.31.250:4750` 只读展示项目和事件，不新增管理接口。视频的双 ID 恢复和 MP4 下载见[视频接入说明](comfybridge-video-plan.md)。

| 层次 | 已部署的 Studio Breeze | ComfyBridge 图片 |
| --- | --- | --- |
| OpenMontage 入口 | `tts_selector` → [BreezeTTS(BaseTool)](../tools/audio/breeze_tts.py) | [image_selector](../tools/graphics/image_selector.py) → [ComfyBridgeImage(BaseTool)](../tools/graphics/comfybridge_image.py) |
| 客户端 | [Python 客户端](../tools/_breeze/) 封装分段、缓存、按需启动和 HTTP 调用，兼容旧任务库 | [Python 客户端](../tools/_comfybridge/) 使用 requests、Pillow 和标准库 SQLite，按 Pi 图片插件的协议及恢复规则实现 |
| 远端任务 | NAS 本地 SQLite 任务号。必要时 SSH 启动 Studio，HTTP 同步取 WAV | Bridge 提供可续查的远端任务号，按 MCP 回执取 PNG |

两个入口都遵循 Python [BaseTool 和 ToolResult](../tools/base_tool.py) 契约。图片接入选择 Python 直连，便于保留 Bridge 返回的姿态执行证据，也无需在 NAS 加载 Pi 会话、Bot 配置、Markdown 投递或其他图片后端。保留[现有语音部署](tts.md)。

## Pi 插件调研和接口基线

- `pi-image-generation` 源码和安装版均为 0.1.1（`da6be26`）。核对了 `src/backends/comfybridge.ts`、`options.ts`、`src/media/{inputs,original}.ts` 和 `src/tasks/{store,execute}.ts`。即使同步等待，Pi 也依次使用 `image_submit`、`image_status`、`image_result`。参考其能力刷新、输入快照、回执丢失恢复及文件冲突测试。
- ComfyImageBridge 源码基线为 `5dae4dd`，接口参考该仓库的 `docs/mcp.md` 和 `docs/task-status.md`。NAS 实测服务为 `comfy-image-mcp 0.33.0`，协商协议版本为 `2025-11-25`。每次新提交前通过 `tools/list` 复核三项工具、模型、档位及限制，恢复原任务时保留原参数。
- Pi 支持多后端和画质别名，部分不支持的选项会告警后继续。NAS 只配置本地 Bridge，直接使用 `fast`、`quality`。指定参数无法满足时明确报错，尤其避免把姿态控制当成普通编辑交付。

## 图片参数与产物

| 调用输入 | 处理规则 |
| --- | --- |
| `model`、`preset` | 默认 `chatr-omni` + `fast`。当前 ChatR Fast / Quality 为 8 / 35 步，可显式选 `qwen-image-2.1` 的 6 / 40 步。草稿优先 Fast，正式关键帧可选 Quality。 |
| `prompt`、`n` | 提示词非空且最多 8000 字符。每个任务一张 PNG，拒绝多张请求。 |
| `aspect_ratio` 或 `width` 与 `height` | 映射为 `size`。支持 auto、1:1、2:3、3:2、3:4、4:3、9:16、16:9、21:9 或明确宽高。单边 64–2048 且为 32 的倍数。尺寸冲突或无法精确满足时拒绝。 |
| `generation_mode`、`image_path`、`image_paths` | 文生图不传参考图。编辑按原顺序提交 1–10 张 PNG Base64，使用 `<image1>`、`<image2>` 等标识。拒绝远程 URL、原始工作流和不支持的编辑模式。 |
| `pose_control` | 仅显式开启。要求 ChatR Omni v0.2、恰好两张图，调用方在提示词中标明人物和已知姿态深度图的编号。普通双图编辑不开启。检查 `pose_control_supported`，完成时要求 `pose_control_applied=true`。未生效或缺少执行证据时保留任务号和原因，不交付为成功。 |
| `seed` | 转成 uint64 十进制字符串。当前 UNI 编辑会选取新 seed，记录实际 `seed_used`，不承诺按指定 seed 复现编辑。 |
| `output_path` | 显式指定 `$OPENMONTAGE_PROJECTS_DIR/<项目>/assets/images/<文件>.png`。输入和输出按真实路径限制在同一项目内，拒绝路径穿越、跨项目访问及符号链接越界。 |

静态 PNG 保留原始字节。静态 JPEG、WebP 校正方向后转 PNG，拒绝动画图。检查转换后的单图上限 20 MiB、单边 8192 像素、3200 万像素、合计 32 MiB 及 HTTP 请求体 48 MiB 限制。

核对 JSON-RPC ID、任务号、唯一 PNG、MIME、完整解码、尺寸和 SHA-256。通过后用同目录临时文件原子发布，已有文件仅在摘要一致时复用。成功返回实际 `artifacts` 路径、模型、seed、耗时和零云端费用，`data` 保留任务号、实际档位、尺寸、摘要、姿态结果及可用的排队与执行时间。日志和看板不记录 Base64 或私有快照。

## 任务恢复

1. 提交前生成小写 UUID，即 Bridge 的 `request_id` 和 `task_id`。在 NAS 私有 SQLite 中保存项目、输出路径、调用标识（可用 `external_task_id`）、服务端点、规范化参数、有序输入快照及摘要。用 SQLite 唯一约束和本机进程文件锁防止重复提交。同一调用标识对应不同参数时报冲突。
2. 持久化待确认状态后调用 `image_submit`。回执丢失时先以原 UUID 查询。仅当从未确认受理且返回 `task_not_found` 时，才允许以原 UUID、原参数和快照重放。已受理任务丢失、过期或失败时保留诊断信息。
3. 按 `status_detail.poll_after_seconds` 续查。对队列满、暂时不可用和传输错误有限退避。遇到 `submission_uncertain` 续查原任务，遇到 `next_action=inspect` 停止自动处理。禁止因超时另建任务。
4. `completed` 后调用 `image_result`。取图中断时只续取，发布中断时先校验已有文件。校验失败保留原因，不覆盖冲突文件。
5. `execute()` 默认等待。等待超时返回含任务号和恢复信息的未成功 `ToolResult`。容器重启后由 Agent 重新调用恢复，不增加常驻调度进程。任务记录与制作阶段 checkpoint 分开，只有校验通过的产物才能进入 `asset_manifest`。

## 调用与恢复约定

Agent 使用 [图片技能](../.agents/skills/comfybridge-image/SKILL.md) 和 `image_selector`。目前生产环境禁止实际调用。下面是启用后单张文生图的参数示例，项目须先由 OpenMontage 初始化。

```json
{
  "preferred_tool": "comfybridge_image",
  "model": "chatr-omni",
  "preset": "fast",
  "prompt": "<已确认的场景描述>",
  "aspect_ratio": "16:9",
  "external_task_id": "scene-001-v1",
  "output_path": "/data/projects/demo/assets/images/scene-001-v1.png"
}
```

- 输出使用项目内绝对路径、`projects/<项目>/assets/images/…`，或配合 `project_dir` 的项目相对路径。参考图相对路径以输出所属项目为基准。单图传 `image_path`，多图传 `image_paths`，不要混用。
- 私有 SQLite 用项目和 `external_task_id` 去重。省略标识时按项目和输出路径去重。首轮冻结有序 PNG 快照，之后同参数调用始终恢复原任务，即使原图已变更或删除。新版本请使用新的标识和输出路径。路径相同但参数冲突会报错。
- 默认等待 600 秒，可用 `poll_timeout` 调整，最长 3600 秒。超时后从失败回执的 `data.task_id` 核实任务，再以原参数续查。收到 `resume_active_job_first` 时先处理原任务。遇到 `inspect_job` 时核对 Bridge 记录，禁止盲目创建新任务。
- 成功时 `artifacts[0]` 为项目 PNG，`data` 包含任务 ID、实际档位、seed、尺寸、摘要、姿态结果和可用的计时信息。保留私有任务库和输入快照用于恢复，备份及清理时按私密素材处理。

## NAS 配置

[Compose 覆盖文件](compose.providers.yaml) 同时管理 Breeze 与图片配置。镜像 `openmontage:nas-15f5462` 已在 NAS 本机构建并运行。

```dotenv
OPENMONTAGE_IMAGE_TOOL=comfybridge_image
COMFYBRIDGE_MCP_URL=http://192.168.31.192:8787/mcp
COMFYBRIDGE_IMAGE_MODEL=chatr-omni
COMFYBRIDGE_IMAGE_PRESET=fast
COMFYBRIDGE_STATE_DIR=/data/comfybridge
COMFYBRIDGE_IMAGE_CONCURRENCY=1
COMFYBRIDGE_IMAGE_ENABLED=0
```

沿用 [TTS 选择器](../tools/audio/tts_selector.py) 的部署限定方式，统一约束图片候选、排名、估价和回退。未设置限定时保留上游行为。NAS 遇到配置缺失、服务不可用或路由冲突时停止，禁止切换云端、图库或原始 ComfyUI。端点只取部署配置，禁用环境代理和重定向。HTTP 仅限可信局域网。

数据盘 `/srv/mergerfs/storage/nas_workspace/openmontage/comfybridge` 挂载到 `/data/comfybridge`，存放 `tasks.sqlite` 及 `inputs/<task-id>/`，与 `projects`、`speech` 平级。保留现有 TTS 挂载。镜像只在 NAS 独立检出中构建，不安装模型或 GPU 依赖，不改变端口、DNS、nginx 或 Toonflow。

## 检查与验收

在 NAS 部署目录执行以下检查。脚本检查路由和状态目录的临时文件读写，向 Bridge 发送初始化、初始化通知和工具清单请求，并通过同源 HTTP GET 检查视频能力。探测客户端禁止调用任何 MCP 工具。

```bash
cd /root/workspace/openmontage
docker compose exec -T backlot python - < src/deploy/check_comfybridge.py
./manage status
```

| 验收层 | 2026-12-27 结果 |
| --- | --- |
| 本地离线与回归测试 | 图片、选择器、TTS、技能指针、回退名称和 Backlot 相关测试共 658 项通过 |
| NAS 断网容器 | 56 项图片模拟测试与 28 项 Breeze 测试通过。覆盖队列拒绝、回执丢失、重启、去重、端点与文件校验 |
| NAS 数据盘跨容器恢复 | 两个断网容器共用临时目录。模拟提交时中断，第二个容器沿用原 UUID 续查，校验并原子保存测试 PNG，确认 Backlot 完成事件。临时数据已清理 |
| NAS 运行实例 | 发现 ChatR Omni、Qwen Image 2.1、fast、quality、最多 10 张参考图及 pose_control。图片目录无任务，TTS 仍限定为可用的 breeze_tts，看板健康 |
| 真实模型验收 | 未执行。待明确授权后，先用合成素材做单张 Fast 样例，随后验证 Quality、单图与多图编辑、姿态证据、任务恢复、看板、资产清单、checkpoint 和资源占用 |

只有明确允许真实模型验收后，才将 NAS 的 `compose.override.yaml` 中 `COMFYBRIDGE_IMAGE_ENABLED` 设为字符串 `"1"`，校验 Compose 并通过 `./manage start` 重建容器。该开关只从部署环境读取。关闭时设回 `"0"` 并重建。切换前先核实在途任务，重建容器不会取消已由 Bridge 受理的任务。

## 回滚

保留数据盘项目、语音、任务库与快照。排空在途任务并另存当前配置后，可恢复仅有 Python TTS 的前一版镜像及原 Compose 文件。

```bash
set -e
cd /root/workspace/openmontage
docker image inspect openmontage:nas-353a4dc >/dev/null
cp before-comfybridge/.env before-comfybridge/compose.yaml before-comfybridge/compose.override.yaml before-comfybridge/manage .
docker compose config -q
./manage start
./manage status
```
