# OpenMontage 在 NAS 上的部署与回滚

看板入口为 [项目列表](http://192.168.31.250:4750/) 和 [模拟项目](http://192.168.31.250:4750/p/nas-backlot-smoke)。仅在可信局域网使用。Backlot 提供只读 HTTP，没有登录或 TLS。能访问端口的设备可以查看项目和素材，Host 白名单不能代替访问控制。不要做公网映射。项目写入者须可信，凭据和私人配置应放在项目树之外。

- Mac mini 负责开发、构建和 Agent 调度。NAS 的 `/root/workspace/openmontage` 保存 Compose、管理脚本和部署变量。
- 唯一数据挂载为 NAS 的 `/srv/mergerfs/storage/nas_workspace/openmontage/projects` → `/data/projects`。Agent 通过 SSH 执行 `docker compose exec -T backlot …`，读写同一目录。务必将工作区、源文件和最终输出放在 `$OPENMONTAGE_PROJECTS_DIR/<id>/` 下。容器内临时目录、缩略图缓存和 Remotion 暂存目录可随容器重建丢失。
- 本地 `python -m backlot open <id>` 保留回环行为。容器运行 `python -m backlot serve`，监听 0.0.0.0，宿主机只绑定 192.168.31.250:4750。默认信任 localhost 与 127.0.0.1，`BACKLOT_ALLOWED_HOSTS` 以逗号追加精确域名或 IPv4，省略端口，禁用通配符。当前只追加 NAS IP。[可选域名配置](openmontage.conf.example) 未启用。无需调整 DNS、nginx、Toonflow 或其他服务。
- 管理脚本以 Compose 项目、服务、工作目录和容器 ID 确认归属。记录的主机 PID 只供诊断。Docker 以 detached 模式运行，标准输入关闭，输出由 Docker 日志驱动轮转。SSH 断开不会给容器发挂断信号。向 tini 显式发 SIGHUP 会导致服务退出（隔离测试退出码 129），不要以此重载。未设置开机自启或故障自动恢复。

## 构建与发布

从分支仓库根目录执行。构建使用 Python 3.12、上游 Makefile 的 install-dev 目标（模拟脚本依赖 pytest）、Node 24.22.3、Remotion 的 npm ci 和固定版本 HyperFrames 0.10.78。未安装 GPU 推理栈或模型。不要复制本地 .env 或上传项目素材到镜像仓库。

```bash
set -eo pipefail
nas=root@192.168.31.250
dest=/root/workspace/openmontage
docker build --platform linux/amd64 -t openmontage:nas-dev .
tag=openmontage:$(docker image inspect -f '{{.Id}}' openmontage:nas-dev | cut -c8-19)
docker tag openmontage:nas-dev "$tag"
docker save "$tag" | gzip -1 | ssh "$nas" docker load
echo "$tag"
```

首次安装时在 NAS 上确认 `mountpoint -q /srv/mergerfs/storage` 成功，并检查 `ss -Hlt 'sport = :4750'` 无输出。仅对新目录执行下列初始化。

```bash
set -e
mountpoint -q /srv/mergerfs/storage
mkdir -m 0700 /root/workspace/openmontage
cd /srv/mergerfs/storage/nas_workspace
mkdir -m 0700 openmontage openmontage/projects
chown 1000:100 openmontage openmontage/projects
```

回到构建终端。更新前确认无正在运行的渲染，保留旧镜像、配置及数据备份。此部署的 .env 仅记录镜像标签。

```bash
ssh "$nas" "cd $dest && if test -f .env; then mkdir -p previous && cp .env compose.yaml manage previous/; fi"
scp compose.yaml deploy/manage deploy/check_render.sh "$nas:$dest/"
ssh "$nas" "cd $dest && echo OPENMONTAGE_IMAGE=$tag > .env && ./manage start"
ssh "$nas" "cd $dest && ./manage status"
```

管理脚本支持 `start`、`stop`、`restart`、`status`，状态保存在 `.backlot.state`。健康异常时检查 `docker compose logs --tail 100 backlot`、挂载点、端口及目录权限。宿主机重启后先确认数据盘已挂载，再执行 `./manage start`。

## 验证

在 NAS 部署目录运行 `./check_render.sh` 可复测三种渲染工具。镜像内置 Chromium headless shell、中文字体及离线 npm 调用入口。按上游工具使用 PATH 中的 ffmpeg、npx remotion 和 npx hyperframes，顶层渲染通过 flock 串行，FFmpeg 使用单核，Remotion 并发和 HyperFrames workers 都为 1。浏览器和打包子进程仍可能占用多个核心。避免绕开入口直接调用二进制。测试只用本地合成素材，实际作品若引用 CDN 仍需要单独本地化。

在两台 Mac 分别运行 `python3 deploy/check_lan.py <新项目名> --watch`，等待连接，再在 NAS 部署目录运行以下命令。模拟脚本会删除同名项目，因此必须先确认名称未使用。模拟事件和费用均为测试值。

```bash
docker compose exec -T backlot sh -ec '
  id=nas-backlot-check-01
  echo "$id"
  p="$OPENMONTAGE_PROJECTS_DIR/$id"
  test ! -e "$p" && test ! -L "$p" || exit 1
  python scripts/backlot_simulate_run.py --fast --project "$id"
  ffmpeg -nostdin -f lavfi -i testsrc2=s=640x360:r=24 -t 4 -c:v libx264 -pix_fmt yuv420p -movflags +faststart "$p/renders/test.mp4"
'
```

完成后在两台 Mac 运行 `python3 deploy/check_lan.py <项目名>`。Studio 未检出代码时可在 Mini 运行 `ssh hoholiday@192.168.31.189 python3 - nas-backlot-smoke < deploy/check_lan.py`。持久化检查可在 NAS 数据目录用 `find nas-backlot-smoke -type f -print0 | sort -z | xargs -0 sha256sum > /root/workspace/openmontage/smoke.sha256` 建立基线，重启后在同目录用 `sha256sum -c /root/workspace/openmontage/smoke.sha256` 核对。

## 2026-12-27 验收

- 本地 Backlot 测试 90 项通过。NAS 镜像 openmontage:d4e56375bb3c，运行 UID 1000 和 GID 100，无 Docker socket。Mini 与 Studio 的 HTML、项目列表、SSE、PNG、视频海报、MP4 Range、AVPlayer 播放、Host 拒绝和路径越界检查通过。指向外部测试目录的项目、状态、事件、媒体和缩略图请求均被拦截。
- 使用模拟项目 nas-backlot-smoke 验证换镜像重建和普通重启，20 个文件的 SHA-256 一致。容器空闲约 36–45 MiB、CPU 约 0.4%。以下为单次小样，不能外推长片性能。

| 工具 | 合成输入 | 实测耗时 |
| --- | --- | --- |
| FFmpeg 5.1.9 | 640×360，24 fps，4 秒，H.264 单线程 | 0.695 秒 |
| Remotion 4.0.484 | 320×180，12 fps，1 秒，中文静态画面 | 5.22 秒 |
| HyperFrames 0.10.78 | 同尺寸和帧数，draft | 2.56 秒 |

两次浏览器渲染顺序执行，docker stats 采样最高约 670 MiB 和 193% CPU（约两个核心）。继续保持并发 1。当前没有接入生成 Provider 或传入云端密钥，禁止在本阶段调用真实生成。后续仍按 Guide、pipeline、Tool Registry 和 checkpoint 流程接入本地服务。

## 回滚

在 NAS 部署目录执行 `./manage stop` 可停用看板，保留数据。版本回退时，确认上一版镜像仍在，再恢复前次备份的 `.env`、`compose.yaml` 和 `manage`，执行 `./manage start && ./manage status` 并复测。首次验收的上一镜像配置单独保存在 `.env.previous`，与当前 Compose 兼容。回退镜像不会撤销工具写入的数据。不要清理项目目录、共享 Docker 卷或其他服务。
