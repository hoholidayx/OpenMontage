# NAS 直连 Studio Breeze

入口为 OpenMontage 的 `tts_selector`。部署覆盖文件将可选工具限定为 `breeze_tts`，没有配置或服务故障时返回错误。图片和视频与语音相互独立。语音链路不经过 ComfyBridge，没有云端密钥或自动付费回退。Backlot 仍只读，生产工具通过 SSH 和 Compose 在 NAS 里调用。

## 工作方式

1. NAS 中的 [Python Provider](../tools/audio/breeze_tts.py) 检查本地配置、音色别名、参数和项目内 WAV 路径。注册表的 available 表示客户端已配置，查询不会启动 Studio。
2. [Python 客户端](../tools/_breeze/) 负责分段、请求、SQLite 持久化、合并和发布。语音不需要 Node、TypeScript、typebox 或 Pi。镜像中 Node 继续供渲染工具使用。每个输出路径加进程锁，只有缺少片段时才竞争 Studio 锁，取得锁后再查一次缓存。进程退出后操作系统释放锁。不要同时运行新旧版本处理同一任务库。
3. 只有片段缓存未命中时才预检 Studio 的 OpenAPI。确认端口拒绝连接时，通过 SSH 调用 Studio 的 `~/workspace/tts-runtime/.venv/bin/python studio/service.py start`。服务已就绪时直接使用。超时、路由不匹配或 SSH 失败都不重启现有进程。
4. NAS 从局域网复核服务后请求 `http://192.168.31.189:8002/v1/audio/speech`。文本和参考音配置只发往 Studio。该 HTTP 服务没有 TLS，限可信内网。Breeze 保留 3600 秒空闲自动退出设置，缓存命中不会续期。
5. 返回原生 ToolResult。HTTP 同步返回完整 PCM16 WAV，`data.job_id` 是 NAS 上的本地任务号。任务号、模型、音色版本、seed、逐段参数、时长和实际路径可用于记录资产。生成等待时间见 `duration_seconds`，音频时长见 `data.audio_duration_seconds`。项目文件发布采用临时文件校验后原子替换。私有任务和原件在数据盘的 `openmontage/speech`，与看板的 `projects` 平级。

## 使用与验收

NAS 目录为 `/root/workspace/openmontage`，当前可选音色为 `demo`（默认）和 `demo-alt`。均为 Studio 已登记的服务端参考音，未复制个人音色。传入 `voice` 或 `voice_id`，表演指导使用 `instructions` 或 `instruct`。只接受纯文本、WAV、0 至 4294967295 的 seed 和 0.8 至 1.25 倍的 speed。变速在 NAS 合并后执行一次 FFmpeg atempo。不要在工具输入中传服务地址、SSH 参数或参考音路径。

以下命令在 NAS 运行。先检查服务状态，再执行原有样例和独立 Python 迁移样例。两条验收命令都会在未命中缓存时真实合成一句话，再用相同输入核对任务号、缓存、SHA-256 和解码。

```bash
cd /root/workspace/openmontage
ssh -nT -o BatchMode=yes hoholiday@192.168.31.189 'cd ~/workspace/tts-runtime && .venv/bin/python studio/service.py status'
docker compose exec -T backlot python - < src/deploy/check_speech.py
docker compose exec -T backlot python - --native < src/deploy/check_speech.py
```

[验收 WAV](http://192.168.31.250:4750/media/nas-speech-smoke/assets/audio/studio.wav) 位于 `/data/projects/nas-speech-smoke/assets/audio/studio.wav`。实际作品依照 Agent Guide 的导演技能、审批与 checkpoint 机制执行，工具调用示例见 [验收程序](check_speech.py)。

同样的输入、音色映射和输出路径恢复原任务。相同 seed 的另一条任务可复用原速片段。若未指定 seed，首次请求随机选择，原任务重放时沿用。没有常驻任务进程，中断后用相同调用恢复。若出现 blocked，请修复空间、权限或 FFmpeg 后再恢复。遇到 uncertain，请先核对任务号与 Studio 的 `logs/speech.log`，禁止自动重发。确认需要新尝试后使用新的 `request_id`。已完成的片段仍可命中缓存。

## 兼容与恢复

[请求模块](../tools/_breeze/request.py) 保留原任务、分段摘要的字段顺序和 UTF-16 偏移。新任务以约 100 个 UTF-16 单元为预算，优先保留段落、完整句、分句和表演提示。段落间插入 350 ms 静音，句内切分不补停顿。原客户端使用 Intl.Segmenter，Python 使用标点规则，长篇或混合语种的新任务在缩写、引号等边界可能分段不同。已保存的未完成任务使用原 plan，已完成的任务直接校验原件。新任务保存实际逐段参数。

[任务模块](../tools/_breeze/jobs.py) 在 POST 前持久化发送标记，收到完整 PCM16 后先写缓存再推进片段下标。恢复时，如果已发送且找不到有效片段，返回 uncertain。任务和原件在 NAS 本地持久化。输出目录、私有配置和状态库需要分开保存。状态库可能包含未完成任务的文本和参考音映射，禁止通过 Backlot 暴露。

## 配置与 SSH

容器以只读方式挂载 NAS 部署目录里的 `breeze.json` 到 `/run/secrets/breeze.json`，路径由 `BREEZE_CONFIG` 指定。仅管理员配置服务地址和服务端音色，私有配置不进入 Git 或镜像。保留 `OPENMONTAGE_TTS_TOOL=breeze_tts`、`BREEZE_STATE_DIR=/data/speech` 和原有 Studio SSH 密钥。首次安装按下列结构填写真实值，并设置所有者 1000:100、权限 0600。

```json
{
  "defaultVoice": "demo",
  "defaultBackend": "studio",
  "backends": {
    "studio": {
      "adapter": "breeze-mlx",
      "baseURL": "http://192.168.31.189:8002/v1",
      "model": "<Studio 模型标识>",
      "speed": "local",
      "ensureStarted": true,
      "voices": {
        "demo": {
          "revision": "<音色版本>",
          "ref_audio": "/<Studio 已登记参考音路径>",
          "ref_text": "<参考音原文>"
        }
      }
    }
  }
}
```

从旧版本迁移时先排空任务，备份 Compose、原始 WAV 和 SQLite 数据库（使用 SQLite backup）。在 NAS 部署目录执行 `test ! -e breeze.json && install -m 0600 -o 1000 -g 100 pi-speech/config.json breeze.json`，保留原有字段顺序以复用任务号。旧目录仅留作回滚，新容器不挂载。使用原任务库，无需重新导入音频或安装客户端。

Studio 的 `hoholiday` 账号有两个独立的公钥条目。NAS 主机的 `hoholiday-ovm-to-studio` 允许普通 SSH 登录，其私钥只在 NAS 主机。容器的 `openmontage-breeze-start` 只允许来自 NAS 的固定启动命令。容器只读挂载 `studio-ssh/` 到 `/home/montage/.ssh`，该目录由 UID 1000 持有、权限 0700，私钥权限 0600。重建时用独立密钥，配置目标 IP、User hoholiday、IdentitiesOnly yes、StrictHostKeyChecking yes 和已核对的 Ed25519 主机公钥。Studio 的容器公钥行使用以下前缀，后接空格和公钥。

```text
from="192.168.31.250",restrict,command="cd ~/workspace/tts-runtime && TTS_HOST=192.168.31.189 TTS_PORT=8002 .venv/bin/python studio/service.py start"
```

在 NAS 上按 [构建文档](README.md) 构建和备份，在启动新版之前执行以下命令。更新时一并备份已有的覆盖文件。

```bash
cd /root/workspace/openmontage
mountpoint -q /srv/mergerfs/storage || exit 1
install -d -m 700 -o 1000 -g 100 /srv/mergerfs/storage/nas_workspace/openmontage/speech
install -d -m 700 -o 1000 -g 100 /srv/mergerfs/storage/nas_workspace/openmontage/comfybridge
cp src/deploy/compose.providers.yaml compose.override.yaml
docker compose config -q
```

## Python 迁移验收与回滚

2026-12-27 在 NAS 构建并部署 `openmontage:nas-353a4dc`。隔离容器断网、清空 PATH 后读取旧库副本，原任务 `40eca4eb-8bc2-48a2-a23a-5ac6bef1b21d` 的 WAV 摘要保持一致，改用另一输出路径时命中原片段。NAS 隔离容器的 28 项 Breeze 测试通过。

[Python 版验收 WAV](http://192.168.31.250:4750/media/nas-speech-smoke/assets/audio/native.wav) 使用 demo、seed 45，24 kHz 单声道，4.64 秒。Studio 当时在线，首轮耗时 2.413 秒，再次命中缓存耗时 0.148 秒。任务号为 `100c247f-c8ee-4821-97db-81a148ae2638`，下载文件 SHA-256 为 `54ec589abb714ad35fbe7219a8de89187aef198f470b8fe0720f8343138c51fb`。冷启动分支通过模拟测试，本次没有停掉 Studio 重新拉起。

回到旧客户端时，先排空任务并另存当前配置，在 NAS 部署目录执行以下命令。切换前确认保留了旧镜像及 `pi-speech/`。数据盘的 `speech-before-python/` 仅用于灾难恢复，不用它覆盖新任务。

```bash
set -e
cd /root/workspace/openmontage
test -f pi-speech/config.json
docker image inspect openmontage:nas-2df61f1 >/dev/null
cp before-python-tts/.env before-python-tts/compose.yaml before-python-tts/compose.override.yaml before-python-tts/manage .
docker compose config -q
./manage start
./manage status
```

接入语音前的配置保存在 NAS 的 `before-studio/`。回退到第一阶段时，排空任务，移走 `compose.override.yaml`，恢复该目录中的 `.env`、`manage` 与 `compose.yaml`，运行 `./manage start && ./manage status`。保留数据目录。停用语音自动启动时，只撤销 Studio 上标记 `openmontage-breeze-start` 的公钥。NAS 主机登录权限单独管理。
