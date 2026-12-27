# NAS 直连 Studio Breeze

入口为 OpenMontage 的 `tts_selector`。部署覆盖文件将可选工具限定为 `breeze_tts`，没有配置或服务故障时返回错误。图片和视频与语音相互独立。语音链路不经过 ComfyBridge，没有云端密钥或自动付费回退。Backlot 仍只读，生产工具通过 SSH 和 Compose 在 NAS 里调用。

## 工作方式

1. NAS 中的 Python Provider 检查本地配置、音色别名、参数和项目内 WAV 路径。注册表的 available 表示客户端已配置，查询不会启动 Studio。
2. Node 直接加载 Pi 0.1.2 的语音模块，复用其 SQLite 任务、分段缓存、租约、请求、合并和校验逻辑。NAS 不运行 Pi Agent。Mini 和 NAS 各自维护独立的任务库，不能跨主机去重。
3. 只有片段缓存未命中时才预检 Studio 的 OpenAPI。确认端口拒绝连接时，通过 SSH 调用 Studio 的 `~/workspace/tts-runtime/.venv/bin/python studio/service.py start`。服务已就绪时直接使用。超时、路由不匹配或 SSH 失败都不重启现有进程。
4. NAS 从局域网复核服务后请求 `http://192.168.31.189:8002/v1/audio/speech`。文本和参考音配置只发往 Studio。该 HTTP 服务没有 TLS，限可信内网。Breeze 保留 3600 秒空闲自动退出设置，缓存命中不会续期。
5. 返回原生 ToolResult。HTTP 同步返回完整 PCM16 WAV，`data.job_id` 是 NAS 上的 Pi 任务号。任务号、模型、音色版本、seed、逐段参数、时长和实际路径可用于记录资产。生成等待时间见 `duration_seconds`，音频时长见 `data.audio_duration_seconds`。项目文件发布采用临时文件校验后原子替换。私有任务和原件在数据盘的 `openmontage/speech`，与看板的 `projects` 平级。

## 使用与验收

NAS 目录为 `/root/workspace/openmontage`，当前可选音色为 `demo`（默认）和 `demo-alt`。均为 Studio 已登记的服务端参考音，未复制个人音色。传入 `voice` 或 `voice_id`，表演指导使用 `instructions` 或 `instruct`。只接受纯文本、WAV、0 至 4294967295 的 seed 和 0.8 至 1.25 倍的 speed。变速在 NAS 合并后执行一次 FFmpeg atempo。不要在工具输入中传服务地址、SSH 参数或参考音路径。

以下命令在 NAS 运行。第一条检查服务状态，第二条是显式集成测试，首次会合成一条中文短句，第二次核对任务号、缓存、SHA-256 和解码。重复执行时如原件仍在，直接复用。

```bash
cd /root/workspace/openmontage
ssh -nT -o BatchMode=yes hoholiday@192.168.31.189 'cd ~/workspace/tts-runtime && .venv/bin/python studio/service.py status'
docker compose exec -T backlot python - < src/deploy/check_speech.py
```

[验收 WAV](http://192.168.31.250:4750/media/nas-speech-smoke/assets/audio/studio.wav) 位于 `/data/projects/nas-speech-smoke/assets/audio/studio.wav`。实际作品依照 Agent Guide 的导演技能、审批与 checkpoint 机制执行，工具调用示例见 [验收程序](check_speech.py)。

同样的输入、音色映射和输出路径恢复原任务。相同 seed 的另一条任务可复用原速片段。若未指定 seed，首次请求随机选择，原任务重放时沿用。没有常驻任务进程，中断后用相同调用恢复。若出现 blocked，请修复空间、权限或 FFmpeg 后再恢复。遇到 uncertain，请先核对任务号与 Studio 的 `logs/speech.log`，禁止自动重发。确认需要新尝试后使用新的 `request_id`。已完成的片段仍可命中缓存。

## 私有运行时与 SSH

运行代码在 NAS 构建。完整的 Pi 客户端、配置、音色和私钥均不进镜像或 Git。部署时只读挂载 Pi 语音模块、typebox 和两个服务端音色映射。在开发机上使用已安装依赖的 [Pi 检出](https://github.com/hoholidayx/pi-tts-generation/tree/929dc85546a19d4c95a492c734a0df1616f486b5) 与现有 Pi 配置导出。首次安装时使用新目录，更新时先排空任务，保留上版运行时并重新创建容器。

```bash
set -eo pipefail
mkdir -p .runtime
python3 deploy/stage_speech.py /Volumes/WorkSSD/projects/pi/pi_extensions/pi-tts-generation .runtime/pi-speech
COPYFILE_DISABLE=1 tar --no-xattrs -C .runtime -cf - pi-speech |
  ssh root@192.168.31.250 'set -e; cd /root/workspace/openmontage; test ! -e pi-speech; tar -xf -; chown -R 1000:100 pi-speech'
```

Studio 的 `hoholiday` 账号有两个独立的公钥条目。NAS 主机的 `hoholiday-ovm-to-studio` 允许普通 SSH 登录，其私钥只在 NAS 主机。容器的 `openmontage-breeze-start` 只允许来自 NAS 的固定启动命令。容器只读挂载 `studio-ssh/` 到 `/home/montage/.ssh`，该目录由 UID 1000 持有、权限 0700，私钥权限 0600。重建时用独立密钥，配置目标 IP、User hoholiday、IdentitiesOnly yes、StrictHostKeyChecking yes 和已核对的 Ed25519 主机公钥。Studio 的容器公钥行使用以下前缀，后接空格和公钥。

```text
from="192.168.31.250",restrict,command="cd ~/workspace/tts-runtime && TTS_HOST=192.168.31.189 TTS_PORT=8002 .venv/bin/python studio/service.py start"
```

在 NAS 上按 [构建文档](README.md) 构建和备份，在启动新版之前执行以下命令。更新时一并备份已有的覆盖文件。

```bash
cd /root/workspace/openmontage
mountpoint -q /srv/mergerfs/storage || exit 1
install -d -m 700 -o 1000 -g 100 /srv/mergerfs/storage/nas_workspace/openmontage/speech
cp src/deploy/compose.tts.yaml compose.override.yaml
docker compose config -q
```

本次部署前的配置保存在 NAS 的 `before-studio/`。回退到第一阶段时，排空任务，移走 `compose.override.yaml`，恢复该目录中的 `.env`、`manage` 与 `compose.yaml`，运行 `./manage start && ./manage status`。保留数据目录。停用语音自动启动时，只撤销 Studio 上标记 `openmontage-breeze-start` 的公钥。NAS 主机登录权限单独管理。
