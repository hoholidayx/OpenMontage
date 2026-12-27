# ComfyBridge 图片和视频真实验收

2026-12-27 在 NAS 独立检出构建并部署 `openmontage:nas-2deb6f0`。运行目录 `/root/workspace/openmontage` 的 `compose.override.yaml` 已将图片、视频开关都设为 `"1"`。仓库[初装模板](compose.providers.yaml) 两项均为 `"0"`。生成只由 Agent 主动调用，Backlot 仍只读。保持并发各 1，GPU 调度由 Bridge 管理。

[查看 13 张素材卡](http://192.168.31.250:4750/p/bridge-test-20261227) · [图片契约](comfybridge-image-plan.md) · [视频契约](comfybridge-video-plan.md)

## 范围及结果

只调用指定的本地 Bridge，全部输入为本次生成的测试图和合成深度图。使用 [测试流程](../pipeline_defs/comfybridge-smoke.yaml) 和 [素材指导](../skills/pipelines/comfybridge-smoke/asset-director.md)，通过注册表选择器逐项调用。云端计费 0 美元。测试止于资产审核，不做剪辑、合成或发布。技术验收验证传输、恢复、文件和看板，画面偏差单列。

下表耗时来自回执的 `queued_seconds` 和 `running_seconds`，单位为秒。单次观测包含工作流切换和冷启动影响，不用于比较模型速度。

| 用例 | 模型与模式 | 排队 | 运行 | 抽帧与听检 |
| --- | --- | ---: | ---: | --- |
| fast | ChatR Omni Fast | 8.71 | 9.55 | 橙色工装人物全身，双臂下垂 |
| quality | ChatR Omni Quality | 0.80 | 15.86 | 红球、单白条、浅青背景 |
| edit | Fast 单图 | 0.48 | 17.82 | 球变蓝，白条和构图保留 |
| pair | Fast 双图 | 0.49 | 15.81 | 左红右蓝，普通编辑未应用姿态控制 |
| pose | Fast 姿态 | 0.55 | 18.92 | 双臂按深度图上举，双手出画 |
| wide | Fast 姿态复测 | 0.94 | 20.30 | 增加留白提示，双手与鞋子完整 |
| first | Omni 首帧 | 0.49 | 21.79 | 弹跳和落地声，第 0 帧只有背景 |
| last | Omni 尾帧 | 0.96 | 19.62 | 红球由左滚入，停在中央 |
| both | Omni 首尾帧 | 0.27 | 20.62 | 同图引导两端，尾帧接近原图，开场仍缺球 |
| refs | Omni 双独立参考 | 0.31 | 21.67 | 两球相碰，左右顺序正确 |
| mixed | Omni 首帧与独立图 | 0.62 | 19.58 | 首帧红球，蓝球从右进入，碰撞声可辨 |
| silent | DWD 单首帧静音 | 0.25 | 29.11 | 红球向右滚动，文件无音轨 |
| hold | Omni 首帧复测 | 1.02 | 22.70 | 明确开场停留并加长，首帧有球，片尾部分出画 |

- 6 张 512×512 PNG。两次姿态任务均有 `pose_control_supported=true`、`pose_control_applied=true` 的执行证据。编辑实际 seed 以回执为准。
- 7 段 320×320、24 fps H.264 MP4。6 段 22 帧约 0.917 秒，hold 请求 36 帧、交付 39 帧即 1.625 秒。Omni 均含 AAC 32 kHz 立体声，部分冲击声接近 0 dBFS，混音前检查峰值。首尾帧是引导条件，严格衔接需审核真实首尾帧。未做补帧或替换。
- `fast` 和 `first` 在 4 秒、5 秒等待超时后跨进程续查原任务。7 条视频的请求键与任务号分别保存，各只提交一次。复核所有输入槽位、快照及输出 SHA-256。重建容器后 13 个输出和 1 张深度图摘要一致，断网容器重复 pose、hold 均命中原缓存。
- NAS 单次选择器进程峰值 RSS 约 76–86 MiB。等待推理时容器抽样约 92–98 MiB、CPU 低于 1%。这些是 NAS 侧观测，不包含 Bridge 主机 GPU 用量。
- Mini 与 Studio 均核验项目、13 张素材卡、媒体摘要、海报、7 个 MP4 Range 请求、Host 和路径拦截。两机 AVPlayer 均收到 hold 和 silent 的播放结束通知。Mini 收到实时 SSE 更新。修复了短于 1.5 秒的片段无法取海报的问题。
- 本地相关回归最终 815 项通过。NAS 断网分两次跑通 Provider 与验收脚本 150 项及 Backlot 服务端 45 项。未实测 Qwen、DWD 有声、高清长片、最大参考图数量或并发压力。丢失提交回执、坏文件及磁盘故障仍使用离线模拟测试。

## 复测

在 NAS 部署目录执行。第一组只读，不会提交。两个选择器都必须可用且仅允许各自的本地工具。

```bash
cd /root/workspace/openmontage
./manage status
docker compose exec -T backlot python - < src/deploy/check_comfybridge.py
docker compose exec -T backlot python -m scripts.comfybridge_smoke bridge-test-new check
```

以下命令有真实推理成本，只在获得授权后使用。为新验收指定未占用的 `bridge-test-` 前缀项目。按上表依赖逐条运行[用例](../scripts/comfybridge_smoke.py)，每次只选择一个名称。首次从 fast 开始，超时后重复同一项目和用例以续查，不要修改参数或改名重提。

```bash
docker compose exec -T backlot python -m scripts.comfybridge_smoke bridge-test-new fast --live
```

验收脚本记录阶段进度，保留每个任务的实际参数、路径和回执。审核后 Agent 用 `lib.checkpoint.write_checkpoint` 将 `assets` 写为 `awaiting_human`，不代替用户批准。原项目目录为 `/data/projects/bridge-test-20261227`，包含 `artifacts/asset_manifest.json`、`artifacts/scene_plan.json`、`checkpoint_assets.json` 和素材。任务库与快照保留在 `/data/comfybridge`，不会从 Backlot 提供下载。

## 关闭生成及回滚

确认没有在途任务，另存当前配置。只需停止生成时，将运行覆盖文件中相应的 `COMFYBRIDGE_IMAGE_ENABLED` 或 `COMFYBRIDGE_VIDEO_ENABLED` 设回 `"0"`，运行 `docker compose config -q && ./manage start`，再执行只读检查。保留新镜像可继续预览短片。重建不会取消已受理的远端任务。

如需恢复到真实验收前的仅发现版本，使用 NAS 上的专用备份。旧版缺少测试流程定义和短片海报修复。保留项目、任务库、Breeze 及所有输入快照。

```bash
set -e
cd /root/workspace/openmontage
docker image inspect openmontage:nas-283b3a0 >/dev/null
cp before-bridge-live/.env before-bridge-live/compose.override.yaml .
docker compose config -q
./manage start
./manage status
docker compose exec -T backlot python - < src/deploy/check_comfybridge.py
```
