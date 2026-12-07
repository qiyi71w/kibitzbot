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
- **持久数据**：服务的配置在 `/etc/kibitz/`，状态库和秘密在 `/var/lib/kibitz/`（只有 `kibitz` 可读）；运行区在 `/srv/kibitz-run/`（独立的卷，Docker 数据、状态目录、clone 池都在这里，各有项目配额）。

## 1. 用户、数据卷和目录

```sh
sudo useradd --system --create-home --shell /usr/sbin/nologin kibitz-run
sudo useradd --system --no-create-home --shell /usr/sbin/nologin kibitz-proxy
sudo useradd --system --home-dir /var/lib/kibitz --shell /usr/sbin/nologin kibitz
sudo usermod -aG kibitz-run kibitz
# kibitz-run 需要 subuid/subgid 区间（useradd 通常已分配，没有时补上），并且开机即启动用户管理器
grep kibitz-run /etc/subuid /etc/subgid
sudo loginctl enable-linger kibitz-run
```

### 数据卷

运行区放在一块单独的卷上（`<data-device>`，例如单独挂载的 100G 块设备），Docker 镜像、缓存和运行目录写满它也不影响系统盘。卷用 ext4，带 `quota` 和 `project` 特性，以 `prjquota` 挂载，这样 Docker 数据、状态目录和 clone 池可以各有一个硬上限：

```sh
# mkfs 会清空 <data-device>；已有数据的 ext4 卷在卸载状态下改用 tune2fs -O quota,project <data-device>
sudo mkfs.ext4 -L kibitz-run-data -O quota,project <data-device>
sudo install -d -m 0755 /srv/kibitz-run
echo "UUID=$(sudo blkid -s UUID -o value <data-device>) /srv/kibitz-run ext4 defaults,noatime,nofail,prjquota 0 2" \
  | sudo tee -a /etc/fstab
sudo systemctl daemon-reload
sudo mount /srv/kibitz-run
findmnt -no FSTYPE,OPTIONS /srv/kibitz-run    # ext4，选项里要有 prjquota
sudo apt-get install quota                     # setquota、repquota
```

主机关闭了内核模块自动加载时，先 `sudo modprobe quota_v2`，并把 `quota_v2` 写进 `/etc/modules-load.d/` 下的一个文件。

### 目录

```sh
sudo install -d -o kibitz-run -g kibitz-run -m 0750 /srv/kibitz-run /srv/kibitz-run/run
sudo install -d -o kibitz-run -g kibitz-run -m 0700 /srv/kibitz-run/docker
sudo install -d -o kibitz -g kibitz-run -m 2770 /srv/kibitz-run/state /srv/kibitz-run/clones
sudo install -d -o root -g root -m 0755 /etc/kibitz
sudo install -d -o kibitz -g kibitz -m 0700 /var/lib/kibitz /var/lib/kibitz/secrets
```

`/etc/kibitz` 本身对所有用户可读：第 2 步的出网代理以 `kibitz-proxy` 运行，要读这里的白名单。这个目录里只有配置，不放秘密；配置文件、profile 和镜像定义都归 root、组 `kibitz`，`profiles_dir` 本身是 0750（各文件的权限见第 5 步），`kibitz-proxy` 进不去。秘密都在只有 `kibitz` 能进的 `/var/lib/kibitz/secrets`。

### 配额

每个运行目录一个项目号，按卷的大小分配上限。下面是 100G 卷上的分法（单位 KiB）：Docker 数据 45G、状态目录 30G、clone 池 10G，软限各低约 10%：

```sh
sudo chattr +P -p 101 /srv/kibitz-run/docker
sudo chattr +P -p 102 /srv/kibitz-run/state
sudo chattr +P -p 103 /srv/kibitz-run/clones
sudo setquota -P 101 41943040 47185920 0 0 /srv/kibitz-run
sudo setquota -P 102 28311552 31457280 0 0 /srv/kibitz-run
sudo setquota -P 103 9437184 10485760 0 0 /srv/kibitz-run
sudo repquota -P -s /srv/kibitz-run
```

`chattr +P` 让目录里新建的文件和子目录继承它的项目号，所以要在目录还空着的时候设置。目录里已经有数据时，先用 `chattr -R -p <项目号>` 给现有文件打上项目号，再给每个子目录加 `+P`；符号链接、设备文件和 socket 打不上项目号，留在项目 0，不计入配额。`repquota` 应列出 101–103 和各自的上限。

确认配额真的生效：建一个临时目录，给它一个 100M 的硬上限，以服务的身份写 200M，写入应在约 100M 处以 `Disk quota exceeded` 失败（root 不受配额限制，所以要以 `kibitz` 写）：

```sh
sudo install -d -o kibitz -g kibitz-run -m 2770 /srv/kibitz-run/state/quota-test
sudo chattr +P -p 199 /srv/kibitz-run/state/quota-test
sudo setquota -P 199 0 102400 0 0 /srv/kibitz-run
sudo -u kibitz dd if=/dev/zero of=/srv/kibitz-run/state/quota-test/f bs=1M count=200
sudo rm -r /srv/kibitz-run/state/quota-test
sudo setquota -P 199 0 0 0 0 /srv/kibitz-run
```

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

重启 `kibitz-run` 的 docker 之前，先让它的用户管理器重新读单元文件：`dockerd-rootless-setuptool.sh` 已经按默认配置启动了 docker，不重新读的话，重启后仍是原来的网络后端和代理。重启后确认环境里有 `slirp4netns` 和主机代理，socket 的组是 `kibitz-run`、权限 0660，`kibitz` 能用它：

```sh
sudo -u kibitz-run XDG_RUNTIME_DIR=/run/user/$RUN_UID systemctl --user daemon-reload
sudo -u kibitz-run XDG_RUNTIME_DIR=/run/user/$RUN_UID systemctl --user restart docker
sudo -u kibitz-run XDG_RUNTIME_DIR=/run/user/$RUN_UID systemctl --user show docker -p Environment
ls -l /srv/kibitz-run/run/docker.sock
sudo -u kibitz DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock docker info --format '{{.SecurityOptions}}'
```

`Environment` 里要有 `DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns` 和 `HTTPS_PROXY=http://127.0.0.1:3128`，`docker info` 的输出里要有 `rootless`。BuildKit 解析 `FROM` 时不走 dockerd 的代理，构建镜像前先用 `docker pull` 拉好基础镜像。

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

`profiles_dir` 里只放这台主机要接入的仓库的 profile（`<owner>/<name>.yaml`），以及它们引用的 `images/<名字>/` 镜像定义，从仓库的 `profiles/` 复制过来，都归 root、组 `kibitz`。profile 文件 0640，`profiles_dir`、`<owner>/` 和 `images/` 目录 0750；镜像定义保留仓库里的读和执行权限，只去掉组和其他人的写权限（Docker 的 `COPY` 会把权限位带进镜像，Exec 镜像以 uid 10001 运行时要靠 other 的执行位），外层 0750 的目录已经挡住了其他用户。复制和核对的命令见[接入指南](profiles.md#5-启用-shadow-mode)。不要直接指向 release 里的 `profiles/`：服务会加载那里的全部 profile。`kibitz profile validate` 列出实际加载的 profile。

秘密文件归 `kibitz`、权限 600，内容不经过命令行参数和终端输出。webhook secret 用随机值：

```sh
sudo -u kibitz sh -c 'umask 077; openssl rand -hex 32 > /var/lib/kibitz/secrets/webhook-secret'
```

App 私钥（下面注册 App 时下载的 `.pem`）复制到 `/var/lib/kibitz/secrets/private-key.pem`，Kuma push 地址写进 `/var/lib/kibitz/secrets/kuma-push-url`，都从安全的渠道传过去，再 `chown kibitz:kibitz`、`chmod 600`。私钥只有 `kibitz` 能读，不进入任何容器；传完删掉下载的副本。

### 注册 GitHub App

kibitzbot 以一个 GitHub App 的身份读写仓库。在 GitHub 的 Settings → Developer settings → GitHub Apps → New GitHub App 注册（App 归组织时，在组织的设置里注册）：

- **GitHub App name**：名字决定 App 的 slug。bot 账号是 `<slug>[bot]`，在 issue 下评论 `@<slug>` 触发分诊；slug 不是 `kibitzbot` 时，在配置里写 `[github] app_slug = "<slug>"`。
- **Homepage URL**：任意，例如 kibitzbot 仓库的地址。
- **Webhook**：勾选 Active，URL 填 `https://<webhook-domain>/webhook/github`，Secret 先填一个临时的随机值。入口在第 8 步才建好，那里的 `kibitz webhook set-url` 会把 URL 和 secret 换成配置里的那个。
- **Repository permissions**：Issues 选 Read and write，Contents 选 Read-only，Metadata 保持 Read-only（必选）；其余都是 No access，Pull requests 也不申请。Organization permissions 和 Account permissions 都不选。
- **Subscribe to events**：只勾 Issues 和 Issue comment。
- **Where can this GitHub App be installed?**：Only on this account。

创建以后：

1. 把 App 设置页上的 App ID 写进配置的 `[github] app_id`。
2. 在同一页的 Private keys 里点 Generate a private key，浏览器会下载一个 `.pem`，按上面的方式放进 `/var/lib/kibitz/secrets/private-key.pem`。
3. 在 Install App 里把它安装到仓库所在的账号或组织，选 Only select repositories，选上要接入的仓库和 shadow 仓库（Draft 发在 shadow 仓库，评审也从那里收）。以后接入新仓库时再把它加进这个安装，见[接入一个仓库](profiles.md#5-启用-shadow-mode)。

## 6. 镜像和 agy 登录

agy 登录用 Harness 镜像起一个一次性容器，所以 Harness 镜像要在登录之前构建好；daemon 上还没有它时，登录脚本提示 `build it first` 退出。profile 的 Exec 镜像在第一次运行时由服务自动构建，基于 Debian 的要临时放行 `deb.debian.org`，见[运维](operations.md#exec-镜像的首次构建)。

构建 Harness 镜像：

1. 备份 `/etc/kibitz/egress-allow.txt`，在末尾临时加上 apt 源和 agy 的下载主机：`archive.ubuntu.com`、`security.ubuntu.com`、`ports.ubuntu.com`（arm64 主机的 apt 源）和 `storage.googleapis.com`，见白名单末尾的注释。代理每个请求都重新读白名单，不需要重启。
2. 以服务的身份拉基础镜像，再构建：

   ```sh
   cd /opt/kibitzbot/current
   sudo -u kibitz env DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock DOCKER_CONFIG=/var/lib/kibitz/docker \
     docker pull "$(sed -n 's/^FROM //p' src/kibitzbot/runtime/images/harness/Dockerfile)"
   sudo -u kibitz env KIBITZ_CONFIG=/etc/kibitz/kibitz.toml \
     DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock DOCKER_CONFIG=/var/lib/kibitz/docker \
     .venv/bin/kibitz credentials status
   ```

   `kibitz credentials status` 先确保 Harness 镜像存在，没有就构建（几分钟），再报告凭据存储。这时还没有登录，它输出 `credentials: none in kibitz-credentials`、退出码为 1，是正常的。构建失败时它打印 `docker build` 的错误；缺主机就按错误补进白名单后重跑。
3. 把白名单恢复成备份，并用 `sha256sum` 核对与备份一致。

然后登录。登录在一个一次性的 Harness 容器里完成，凭据只写进一个 Docker 卷：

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

单元限制服务的内存（`MemoryMax=1G`），并设了 `OOMPolicy=continue`：到达上限时内核杀掉的如果是服务在主机上启动的命令（例如 Replay 重跑时的 `git`），只有那一次运行失败，服务不会因此停下再重启。单元文件有改动时，已部署的主机重新执行上面的 `sed … | sudo install …` 和 `sudo systemctl daemon-reload`，再 `sudo systemctl restart kibitz.service` 才生效。

## 8. webhook 入口

webhook 用一个单独的子域名，DNS 直接指向主机（不经 CDN 代理）。主机上已有的 nginx/openresty 只为它转发 `POST /webhook/github`，其他路径返回 404：

1. 按 `deploy/openresty/webhook-site.conf.template` 写站点配置。先只放 80 端口的 server，测试并重载；用 webroot 方式申请证书（`certbot certonly --webroot -w <acme-root> -d <webhook-domain>`）。
2. 按 `deploy/openresty/certbot-deploy-hook.template` 装续期钩子（`/etc/letsencrypt/renewal-hooks/deploy/<name>.sh`，root 所有，0755）。它把证书复制到站点读取的 `<cert-dir>`，再测试并重载。certbot 只在续期后调用这个目录里的钩子，所以第一次签发的证书要手动跑一次钩子复制过去：

   ```sh
   sudo env RENEWED_LINEAGE=/etc/letsencrypt/live/<webhook-domain> /etc/letsencrypt/renewal-hooks/deploy/<name>.sh
   sudo ls <cert-dir>    # fullchain.pem 和 privkey.pem
   ```

3. 再放上完整的站点配置，测试并重载。
4. 外部测试：`curl -sS -o /dev/null -w '%{http_code}\n' https://<webhook-domain>/` 应为 404，`-X POST https://<webhook-domain>/webhook/github` 不带签名应为 401。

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

它按一次真实运行的方式起容器，检查：Exec 直连任何地址都失败（云元数据、私网、CGNAT、公网和 `--deny` 列出的主机地址），经代理能到 `--allow` 列出的包仓库、到不了别的主机；Exec 里找不到凭据文件和状态目录，挂载除了容器运行时自己的（根文件系统、`/proc`、`/sys`、`/dev` 下的内核文件系统（包括 gVisor 报告为 `dev` 的 `/dev`）、`/tmp`、`/etc/hosts` 这类）之外，只有 worktree、共享缓存，以及 worktree 里四个工作区定制目录的只读空挂载点，这四个目录在 Exec 里删不掉、改不了名、写不进；Harness 经代理只能到 agy 的主机，直连失败。每项一行 JSON，最后一行是汇总，全部通过时退出码为 0；Docker 在探针之外出错（起容器、建网络、清理）时，那一组（Exec 或 Harness）记一行失败的 `exec-aborted` 或 `harness-aborted` 并写明原因，后面的检查和汇总照常输出。加 `--memory` 还会检查内存上限：Exec 不停占用内存，直到碰上运行用户 slice 的内存上限（gVisor 下单个容器的内存上限不生效，起作用的是 slice 的上限），要求探针运行期间 slice 的 `memory.events` 里 `oom_kill` 计数增加、运行用户的 rootless Docker 守护进程（rootlesskit、dockerd、containerd）前后都是同一个进程（没有被杀或重启，结果的 `daemons_changed` 列出变了的），之后能正常起新容器（起不来时 `exec-starts-after-oom` 判为失败并写明原因）。`docker exec` 的退出码和容器是否还在运行只记在结果里，不作判断依据；计数和守护进程读不到时判为失败，结果里写明原因。slice 的计数由运行用户的所有容器共用，所以探针开始前运行用户的 daemon 上除了这次检查自己的容器还有别的容器在跑（或者列不出容器）时，内存一项直接判为失败并列出这些容器（`other_containers`）或原因，不运行探针；等这些容器结束后再跑。运行用户不叫 `kibitz-run` 时用环境变量 `KIBITZ_RUN_USER` 指定（不设或设为空都用 `kibitz-run`）。Exec 镜像里只需要 bash 和 coreutils；探针在镜像里跑不起来或中途出错（例如缺命令、超时）时，对应的检查判为失败，不会当作通过。

另外，运行区共享组的布局（`shared_group`）要在部署主机的 rootless daemon 上、用 gVisor 跑一次 Docker 集成测试（在本机的 rootful Docker 上这部分会跳过；不共享组的那一半在部署主机上没有意义，用 `-k shared-group` 只跑共享组的）。在服务用户能写的一份单独检出里装上开发依赖运行，不要动 `/opt/kibitzbot/current`；`--basetemp` 要在状态目录（setgid、属组 `kibitz-run`）下面的一个子目录里：

```sh
sudo -u kibitz sh -c 'cd <单独的检出> && uv sync --locked && \
  DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock DOCKER_CONFIG=/var/lib/kibitz/docker \
  KIBITZ_DOCKER=1 KIBITZ_DOCKER_RUNTIME=runsc KIBITZ_DOCKER_GIT_IMAGE=<带 git 的 Exec 镜像标签> \
  .venv/bin/pytest -q tests/test_runtime_docker.py -k shared-group --basetemp=/srv/kibitz-run/state/test/t'
```

`KIBITZ_DOCKER_GIT_IMAGE` 指定一个 daemon 上已有、带 bash、coreutils 和 git 的镜像（例如上面隔离检查已经构建的项目 Exec 镜像，标签用 `docker images` 查），用来检查 Exec container 里的 git 能读 checkout 的历史；不设时这一项跳过。

## 10. 告警

在 Uptime Kuma 里建一个 push 监控，心跳间隔不短于 `heartbeat_seconds` 的两倍；把它的 push 地址写进 `kuma_push_url_file`（权限 600）。服务启动后几分钟内监控应变为 up，原因和恢复条件见[告警](operations.md#告警)。
