# 安装

在一台 Linux 主机上部署 kibitzbot 的步骤。仓库的 `deploy/` 里有用到的全部文件，其中 `<run-uid>`、`<webhook-domain>`、`<cert-dir>` 这类尖括号是安装时要换成实际值的占位符。配置项的含义见[运维](operations.md#配置)，隔离设计见 [ADR 0003](adr/0003-isolate-runs-from-shared-host.md) 和[架构](architecture.md#运行环境)。

## 形态

```text
GitHub ──HTTPS──▶ 主机已有的 nginx/openresty（只转发 POST /webhook/github）
                    │
                    ▼ 127.0.0.1:<port>
                  kibitz serve（用户 kibitz）
                    │ unix socket（组 kibitz-run）
                    ▼
                  rootless dockerd（用户 kibitz-run，gVisor）
                    │ 每次运行：Harness、Exec、MCP 中继、两个出网代理
                    ▼ slirp4netns，按 uid 过滤
                  主机出网代理 127.0.0.1:3128（用户 kibitz-proxy，白名单）──▶ 互联网
```

- **三个系统用户**：`kibitz` 运行服务，持有 App 私钥、webhook secret、Kuma push 地址和状态库；`kibitz-run` 运行 rootless Docker，所有容器都在它的用户命名空间里；`kibitz-proxy` 运行主机出网代理。
- **出网**：防火墙按 uid 只允许 `kibitz-run` 连 `127.0.0.1:3128`，只允许 `kibitz-proxy` 连公网地址；代理只放行白名单主机（`deploy/host/egress-allow.txt`），并拒绝解析到私有、链路本地、CGNAT 和回环地址的主机。每次运行的容器内代理再按角色收窄（`[runner] upstream_proxy` 指向主机代理）。
- **资源**：`kibitz-run` 的 user slice 限制 CPU、内存和任务数，容器失控时被杀的只是这个 slice 里的进程，见[并发与资源上限](operations.md#并发与资源上限)。
- **持久数据**：服务的配置在 `/etc/kibitz/`，状态库和秘密在 `/var/lib/kibitz/`（只有 `kibitz` 可读）；运行区在 `/srv/kibitz-run/`（独立的卷，Docker 数据、状态目录、clone 池都在这里）。

## 1. 用户和目录

```sh
sudo useradd --system --create-home --shell /usr/sbin/nologin kibitz-run
sudo useradd --system --no-create-home --shell /usr/sbin/nologin kibitz-proxy
sudo useradd --system --home-dir /var/lib/kibitz --shell /usr/sbin/nologin kibitz
sudo usermod -aG kibitz-run kibitz
# kibitz-run 需要 subuid/subgid 区间（useradd 通常已分配，没有时补上），并且开机即启动用户管理器
grep kibitz-run /etc/subuid /etc/subgid
sudo loginctl enable-linger kibitz-run

sudo install -d -o kibitz-run -g kibitz-run -m 0750 /srv/kibitz-run /srv/kibitz-run/run
sudo install -d -o kibitz -g kibitz-run -m 2770 /srv/kibitz-run/state /srv/kibitz-run/clones
sudo install -d -o root -g kibitz -m 0750 /etc/kibitz
sudo install -d -o kibitz -g kibitz -m 0700 /var/lib/kibitz /var/lib/kibitz/secrets
```

`/srv/kibitz-run` 最好是单独的卷，Docker 镜像、缓存和运行目录写满它也不影响系统盘。

## 2. 出网过滤和主机代理

```sh
sudo install -m 0755 deploy/host/kibitz-egress-firewall /usr/local/sbin/
sudo install -d -m 0755 /usr/local/lib/kibitz
sudo install -m 0644 deploy/host/kibitz-egress-proxy.py /usr/local/lib/kibitz/
sudo install -m 0644 deploy/host/egress-allow.txt /etc/kibitz/egress-allow.txt
sudo install -m 0644 deploy/host/kibitz-egress-firewall.service \
  deploy/host/kibitz-egress-firewall-heal.service deploy/host/kibitz-egress-firewall-heal.timer \
  deploy/host/kibitz-egress-proxy.service /etc/systemd/system/
RUN_UID=$(id -u kibitz-run)
sudo install -D -m 0644 deploy/host/user-service-egress.conf \
  /etc/systemd/system/user@$RUN_UID.service.d/50-kibitz-egress.conf
sudo install -D -m 0644 deploy/host/user-slice-limits.conf \
  /etc/systemd/system/user-$RUN_UID.slice.d/50-kibitz-run-limits.conf
sudo systemctl daemon-reload
sudo systemctl enable --now kibitz-egress-firewall.service kibitz-egress-proxy.service \
  kibitz-egress-firewall-heal.timer
sudo kibitz-egress-firewall check
```

白名单是所有角色需要的主机的并集；接入的 Exec 镜像在 `egress.txt` 里声明了新的包仓库时，也要加进这里。构建镜像时临时加上的主机（文件末尾的注释），构建完删掉。代理每个请求都重新读白名单，不需要重启。

## 3. rootless Docker 和 gVisor

以 `kibitz-run` 安装 rootless Docker（`dockerd-rootless-setuptool.sh install`，需要 `uidmap`、`slirp4netns`），再装 `runsc`（`/usr/local/bin/runsc`，归 root 所有）。然后：

```sh
RUN_HOME=$(getent passwd kibitz-run | cut -d: -f6)
sed "s/<run-uid>/$RUN_UID/" deploy/rootless/daemon.json.template \
  | sudo install -D -o kibitz-run -g kibitz-run -m 0644 /dev/stdin $RUN_HOME/.config/docker/daemon.json
sudo install -D -o kibitz-run -g kibitz-run -m 0644 deploy/rootless/docker.service.d/10-kibitz.conf \
  $RUN_HOME/.config/systemd/user/docker.service.d/10-kibitz.conf
sudo install -D -o kibitz-run -g kibitz-run -m 0644 deploy/rootless/client-config.json \
  $RUN_HOME/.docker/config.json
```

- `daemon.json` 让 dockerd 同时监听两个 socket：`/run/user/<run-uid>/docker.sock` 给 `kibitz-run` 自己，`/srv/kibitz-run/run/docker.sock` 给服务（`kibitz` 经组 `kibitz-run` 访问）。`"group": "root"` 不能省：dockerd 默认把 socket 改给 `docker` 组，而 rootless dockerd 的 user namespace 里那个 gid 映射到 `kibitz-run` 的某个子 gid，服务用户就连不上；userns 里的组 0 对应宿主的 `kibitz-run` 组。数据根在运行区的卷上，`runsc` 用 systrap 平台。
- `10-kibitz.conf` 让容器网络走 slirp4netns，出网包都从 `kibitz-run` 的 socket 发出，被第 2 步的过滤覆盖；dockerd 自己拉镜像经主机代理。
- `client-config.json` 让 `docker build` 里的进程经 `10.0.2.2:3128`（容器看到的主机回环）出网。

重启 `kibitz-run` 的 docker 后，确认 socket 的组是 `kibitz-run`、权限 0660，`kibitz` 能用它：

```sh
sudo -u kibitz-run XDG_RUNTIME_DIR=/run/user/$RUN_UID systemctl --user restart docker
ls -l /srv/kibitz-run/run/docker.sock
sudo -u kibitz DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock docker info --format '{{.SecurityOptions}}'
```

输出里要有 `rootless`。BuildKit 解析 `FROM` 时不走 dockerd 的代理，构建镜像前先用 `docker pull` 拉好基础镜像。

## 4. 安装 kibitzbot

每个版本装在自己的目录里，`current` 指向正在用的版本：

```sh
sudo install -d -m 0755 /opt/kibitzbot/releases
sudo git clone <仓库> /opt/kibitzbot/releases/<commit>
cd /opt/kibitzbot/releases/<commit> && sudo git checkout --detach <commit>
sudo UV_PYTHON_INSTALL_DIR=/opt/kibitzbot/python uv sync --locked --no-dev
sudo ln -sfn /opt/kibitzbot/releases/<commit> /opt/kibitzbot/current
sudo install -d -o kibitz -g kibitz -m 0700 /var/lib/kibitz/docker
sudo install -o kibitz -g kibitz -m 0600 deploy/rootless/client-config.json /var/lib/kibitz/docker/config.json
```

`/var/lib/kibitz/docker` 是服务的 Docker 客户端配置目录（`DOCKER_CONFIG`）。它必须可写：`docker build`（buildx）在里面记录构建状态，放在 `/etc` 下会因只读而构建失败。`config.json` 让构建里的进程经主机代理出网（Exec 镜像的 apt、包仓库），与 `kibitz-run` 自己的客户端配置相同。

## 5. 配置和秘密

`/etc/kibitz/kibitz.toml`（root 所有，组 `kibitz`，0640），按[运维](operations.md#配置)填写；部署主机上与本机开发不同的几项：

```toml
database = "/var/lib/kibitz/kibitz.db"
profiles_dir = "/etc/kibitz/profiles"
clone_pool = "/srv/kibitz-run/clones"

[github]
private_key_file = "/var/lib/kibitz/secrets/private-key.pem"
webhook_secret_file = "/var/lib/kibitz/secrets/webhook-secret"

[runner]
kind = "container"
state_dir = "/srv/kibitz-run/state"
container_runtime = "runsc"
shared_group = true
upstream_proxy = "http://10.0.2.2:3128"

[quota]
reader = "container"

[alerts]
kuma_push_url_file = "/var/lib/kibitz/secrets/kuma-push-url"
```

`profiles_dir` 里只放这台主机要接入的仓库的 profile（`<owner>/<name>.yaml`），以及它们引用的 `images/<名字>/` 镜像定义，从仓库的 `profiles/` 复制过来（root 所有，组 `kibitz`，0640）。不要直接指向 release 里的 `profiles/`：服务会加载那里的全部 profile。`kibitz profile validate` 列出实际加载的 profile。

秘密文件归 `kibitz`、权限 600，内容不经过命令行参数和终端输出。webhook secret 用随机值：

```sh
sudo -u kibitz sh -c 'umask 077; openssl rand -hex 32 > /var/lib/kibitz/secrets/webhook-secret'
```

App 私钥和 Kuma push 地址从安全的渠道复制过去，再 `chown kibitz:kibitz`、`chmod 600`。

## 6. 镜像和 agy 登录

Harness 镜像和 profile 的 Exec 镜像在第一次运行时自动构建；也可以先以服务的身份构建一次，确认白名单够用：服务启动后第一次读额度就会构建 Harness 镜像。构建 Harness 镜像要临时放行 apt 源和 agy 的下载主机（见白名单末尾的注释）；基于 Debian 的 Exec 镜像要临时放行 `deb.debian.org`，见[运维](operations.md#exec-镜像的首次构建)。

登录在一个一次性的 Harness 容器里完成，凭据只写进一个 Docker 卷：

```sh
sudo install -m 0755 deploy/agy-login /usr/local/lib/kibitz/agy-login
sudo /usr/local/lib/kibitz/agy-login
```

脚本打印一个 URL，在自己电脑的浏览器里打开、登录，把页面给出的授权码粘贴回去；结束时用 `agy usage --json` 检查登录，只输出额度池和剩余比例。然后把登录复制进运行环境的凭据存储：

```sh
cd /opt/kibitzbot/current
sudo -u kibitz env KIBITZ_CONFIG=/etc/kibitz/kibitz.toml \
  DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock DOCKER_CONFIG=/var/lib/kibitz/docker \
  .venv/bin/kibitz credentials install --from-volume kibitz-agy-login
```

登录卷里的副本此后不再使用，确认存储里的副本可用后可以删除。

## 7. 服务

```sh
sed "s/<run-uid>/$RUN_UID/g" deploy/service/kibitz.service \
  | sudo install -m 0644 /dev/stdin /etc/systemd/system/kibitz.service
sudo systemctl daemon-reload
sudo systemctl enable --now kibitz.service
journalctl -u kibitz -f
```

单元里没有 `PrivateTmp`：每次运行的 MCP socket 目录建在 `/tmp` 下，由 rootless dockerd 挂进中继容器，两者必须看到同一个 `/tmp`。

## 8. webhook 入口

webhook 用一个单独的子域名，DNS 直接指向主机（不经 CDN 代理）。主机上已有的 nginx/openresty 只为它转发 `POST /webhook/github`，其他路径返回 404：

1. 按 `deploy/openresty/webhook-site.conf.template` 写站点配置。先只放 80 端口的 server，测试并重载；用 webroot 方式申请证书（`certbot certonly --webroot -w <acme-root> -d <webhook-domain>`）；再放上完整配置，测试并重载。
2. 按 `deploy/openresty/certbot-deploy-hook.template` 装续期钩子，续期后把证书复制到站点的证书目录并重载。
3. 外部测试：`curl -sS -o /dev/null -w '%{http_code}\n' https://<webhook-domain>/` 应为 404，`-X POST https://<webhook-domain>/webhook/github` 不带签名应为 401。

最后把 App 的 webhook 指向它（secret 取自配置的文件，不显示），并检查投递：

```sh
sudo -u kibitz env KIBITZ_CONFIG=/etc/kibitz/kibitz.toml \
  /opt/kibitzbot/current/.venv/bin/kibitz webhook set-url https://<webhook-domain>/webhook/github
sudo -u kibitz env KIBITZ_CONFIG=/etc/kibitz/kibitz.toml \
  /opt/kibitzbot/current/.venv/bin/kibitz webhook deliveries
```

GitHub 在 webhook 配置改动后不一定发 `ping`；没有新的投递时，用 `kibitz webhook redeliver <编号>` 重投最近一次，或者在 App 设置页的 Advanced 里重投。期望的状态码是 202。

## 9. 隔离检查

服务装好后，以服务的身份在真实的运行环境里跑一遍隔离检查，全部通过才接入仓库：

```sh
cd /opt/kibitzbot/current
sudo -u kibitz env KIBITZ_CONFIG=/etc/kibitz/kibitz.toml \
  DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock DOCKER_CONFIG=/var/lib/kibitz/docker \
  .venv/bin/python deploy/n1-check.py --exec-image <profiles/images 下的镜像名> \
  --allow <镜像 egress.txt 里的主机>:443 ... \
  --deny <主机的私网地址:端口> <主机的公网地址:端口> <只监听 0.0.0.0 的服务端口> ...
```

它按一次真实运行的方式起容器，检查：Exec 直连任何地址都失败（云元数据、私网、CGNAT、公网和 `--deny` 列出的主机地址），经代理能到 `--allow` 列出的包仓库、到不了别的主机；Exec 里找不到凭据文件和状态目录，挂载只有 worktree、共享缓存，以及 worktree 里四个工作区定制目录的只读空挂载点，这四个目录在 Exec 里删不掉、改不了名、写不进；Harness 经代理只能到 agy 的主机，直连失败。每项一行 JSON，最后一行是汇总，全部通过时退出码为 0。加 `--memory` 还会检查 Exec 用满内存上限时被杀、之后能正常起新容器。Exec 镜像里只需要 bash 和 coreutils。

另外，运行区共享组的布局（`shared_group`）要在部署主机的 rootless daemon 上、用 gVisor 跑一次 Docker 集成测试（在本机的 rootful Docker 上这部分会跳过；不共享组的那一半在部署主机上没有意义，用 `-k shared-group` 只跑共享组的）。在服务用户能写的一份单独检出里装上开发依赖运行，不要动 `/opt/kibitzbot/current`；`--basetemp` 要在状态目录（setgid、属组 `kibitz-run`）下面的一个子目录里：

```sh
sudo -u kibitz sh -c 'cd <单独的检出> && uv sync --locked && \
  DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock DOCKER_CONFIG=/var/lib/kibitz/docker \
  KIBITZ_DOCKER=1 KIBITZ_DOCKER_RUNTIME=runsc \
  .venv/bin/pytest -q tests/test_runtime_docker.py -k shared-group --basetemp=/srv/kibitz-run/state/test/t'
```

## 10. 告警

在 Uptime Kuma 里建一个 push 监控，心跳间隔不短于 `heartbeat_seconds` 的两倍；把它的 push 地址写进 `kuma_push_url_file`（权限 600）。服务启动后几分钟内监控应变为 up，原因和恢复条件见[告警](operations.md#告警)。
