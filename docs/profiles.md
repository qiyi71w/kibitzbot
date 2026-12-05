# Project profile 与接入指南

每个接入的仓库由 kibitzbot 仓库里的一个 Project profile 描述（[ADR 0005](adr/0005-project-profiles-live-in-kibitzbot.md)）：用哪个 Exec 镜像、哪些平台能复现、Classification 打哪些标签、bot 能执行哪些写操作。本文前半部分说明 profile 的格式和核对，后半部分是接入新仓库的步骤；接入步骤也写给代为补全 profile 的 agent。

## 文件位置

```text
profiles/
├── <owner>/<name>.yaml        # 一个仓库一个文件
└── images/<镜像名>/           # Exec 镜像定义
    ├── Dockerfile
    └── egress.txt             # 可选：Exec container 可以经代理访问的主机
```

服务读取配置里 `profiles_dir` 下所有的 `*.yaml`（包括子目录）。文件名不影响加载，以文件里的 `repo` 为准；两个文件声明同一个仓库时两个都不用。

## 格式

```yaml
repo: example/widgets
exec_image: widgets
reproduction_platforms: [linux]
label_map:
  bug: bug
  documentation: documentation
  enhancement: enhancement
  proposal: null
  question: question
  wontfix: wontfix
  invalid: invalid
  duplicate: duplicate
  needs-info: needs-info
write_stage: shadow
reply_language: null
triage_maintainer_issues: false
phase_models: {}
build_hints: |
  Built with Maven: `mvn -B test`.
pr_review: false
```

| 字段 | 必填 | 含义 |
|---|---|---|
| `repo` | 是 | 仓库全名 `owner/name` |
| `exec_image` | 是 | Exec 镜像。是 `images/` 下某个目录的名字时，从该目录构建；否则当作镜像引用直接使用（例如 `python:3.12-slim`），不开放任何出网 |
| `reproduction_platforms` | 是 | 复现 issue 需要的平台，取 `linux`、`windows`、`macos`，至少一个。v1 只能在 `linux` 上执行命令；其他平台只用来在评论里说明需要什么平台 |
| `label_map` | 是 | 8 个 Classification（`bug`、`documentation`、`enhancement`、`proposal`、`question`、`wontfix`、`invalid`、`duplicate`）和 `needs-info` 状态，每个键都要写：映射到仓库里已有的一个标签，或者写 `null` 表示不打标签 |
| `write_stage` | 是 | 写入阶段：`shadow`、`labels`、`comments`、`close-duplicates`，见[运维](operations.md#写入阶段) |
| `reply_language` | 否 | 评论语言，例如 `zh`。默认 `null`：跟随 Verdict 判断的 issue 语言 |
| `triage_maintainer_issues` | 否 | 是否分诊 Maintainer（作者关系为 OWNER、MEMBER、COLLABORATOR）开的 issue。默认 `false`，这类 issue 只在 Maintainer @kibitzbot 时分诊 |
| `phase_models` | 否 | 按阶段覆盖模型，键为 `classification`、`reproduction`、`follow_up`。默认 `{}`：Classification 用 `gemini-4-hydrogen-medium`，其他阶段用账号的默认模型 |
| `build_hints` | 否 | 构建和测试提示，原样写进提示词，不写进 checkout |
| `pr_review` | 否 | v1 只接受 `false` |

只有 `linux` 是可执行平台。`reproduction_platforms` 里没有 `linux` 的项目不会进入 Reproduction：Classification 认为需要复现时，bot 用 Classification 的静态检查结果发一条“当前平台无法复现”的报告。

### Exec 镜像

`images/<镜像名>/` 用 `Dockerfile` 定义 Exec container 的镜像，服务第一次需要时构建，标签带定义内容的哈希，改了定义就会重新构建。镜像要满足运行环境的约定：

- 提供 `bash` 和 coreutils（`sleep`、`timeout`）；
- 以 uid 10001 运行，根文件系统只读，HOME 是可写的 `/tmp`，worktree 挂载在 `/work`，共享缓存挂载在 `/cache`；worktree 根目录的 `.agents`、`.agent`、`_agents`、`_agent` 是只读的空目录（[ADR 0008](adr/0008-hide-workspace-customizations-from-agy.md)），构建不能依赖它们；
- 不含任何凭据。

Exec container 默认不能出网。构建需要下载依赖时，在 `egress.txt` 里每行写一个主机名（`#` 开始注释），容器经出网代理只能访问这些主机的 443 端口；镜像里的构建工具要配置走代理（例如 Maven 的 `settings.xml`，见 `images/lizzieyzy-next/`）。

部署时镜像目录里的文件和目录都去掉组和其他人的写权限（见[接入一个仓库](#5-启用-shadow-mode)），构建不能靠构建上下文里文件的组或其他人写位。Dockerfile 在 `USER 10001` 之后还要改写的文件，用 `COPY --chown=10001:10001` 复制进镜像。

## 核对

profile 加载时先核对格式：未知字段、缺少必填字段、取值不合法（包括 `pr_review: true` 和 `label_map` 缺键），这个 profile 都不会被使用。第一次处理某个仓库的事件之前，服务还要核对 `label_map` 里的标签在仓库中都存在（不区分大小写），缺少时项目暂停。两种核对都是 fail closed：没通过的项目不做任何分诊和写入。bot 从不新建标签。

`kibitz profile validate` 在部署前做同样的核对：

```bash
kibitz profile validate                         # 配置里的 profiles_dir；没有配置文件时用 ./profiles
kibitz profile validate --profiles-dir profiles
```

它对目录里每个 profile 输出一行：`ok:` 表示格式和标签都通过，并说明用什么读取的标签、Exec 镜像从哪个目录构建还是直接使用的引用；`rejected:` 列出所有原因。有任何一个没通过时退出码为 1。标签的读取方式与 `profile draft` 相同（见下）。

## 接入一个仓库

接入分五步：收集事实、补全草稿、核对、Replay 冒烟、启用 Shadow mode。

**在部署主机上接入**：服务的 `profiles_dir`（`/etc/kibitz/profiles`）归 root、组 `kibitz`，服务身份只能读，服务又会加载那里的每个 profile。所以第 1–4 步在一个只给 CLI 用的接入工作区里做，它有自己的配置、profile 目录和状态库；profile 冒烟通过之后，才由 root 装进 `profiles_dir`（第 5 步）。部署目录和秘密的权限都不用动。准备工作区（每次接入前重做一遍，让工作区里有服务当前的全部 profile）：

```bash
S=/var/lib/kibitz/onboarding
sudo install -d -o kibitz -g kibitz -m 0700 $S $S/profiles
sudo cp -r /etc/kibitz/profiles/. $S/profiles/ && sudo chown -R kibitz:kibitz $S/profiles
sudo -u kibitz sh -c "sed -e 's|^database = .*|database = \"$S/onboarding.db\"|' \
  -e 's|^profiles_dir = .*|profiles_dir = \"$S/profiles\"|' /etc/kibitz/kibitz.toml > $S/kibitz.toml"
sudo -u kibitz /opt/kibitzbot/current/.venv/bin/python - "$S" <<'EOF'
import sys
from pathlib import Path
from kibitzbot.config import load_config
s = Path(sys.argv[1])
config = load_config(s / "kibitz.toml")
for key, want in (("database", s / "onboarding.db"), ("profiles_dir", s / "profiles")):
    if getattr(config, key) != want:
        sys.exit(f"{s}/kibitz.toml: {key} is {getattr(config, key)}, not {want}")
EOF
K="sudo -u kibitz env KIBITZ_CONFIG=$S/kibitz.toml DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock \
  DOCKER_CONFIG=/var/lib/kibitz/docker /opt/kibitzbot/current/.venv/bin/kibitz"
```

- 工作区的配置只换了 `database` 和 `profiles_dir`，App 凭据、运行环境和 clone 池与服务相同。工作区里的文件归 `kibitz`，用 `sudo -u kibitz` 编辑。
- `sed` 只改写行首的 `database = ` 和 `profiles_dir = `。服务的配置换了别的合法写法（缩进、带引号的键等）时改写不到，工作区就会沿用服务的状态库和 profile 目录，冒烟会写进服务的库。所以生成之后用 kibitzbot 自己读配置的代码核对这两项：不是工作区的值时命令报错、以非零状态退出，这时不要继续，手工改好 `$S/kibitz.toml` 再执行一次核对命令。
- 状态库是单独的一份。GitHub 的投递只进服务的状态库；工作区里的 `replay run` 跑队列时会先处理库里已收到、还没路由的事件，再按 live 优先跑任务，但它看到的是工作区的库，所以新仓库在冒烟完成之前不会被分诊、不会出 Draft。冒烟结果也只在这份库里，不计入服务那边升档门槛的样本数。
- 工作区的 profile 目录先复制服务现有的 profile：运行环境按配置的 profile 目录判断哪些 Exec 镜像还在用，定期删掉其余的；只放新 profile 会把其他项目的镜像删掉。
- 运行锁跟着状态库走，工作区和服务不是同一把锁，`replay run` 不会因为服务在跑而停下。所以第 4 步跑冒烟时要停服务，保证同一时间只有一次运行。第 1–3 步不运行 agent，服务照常运行。

### 1. 收集事实：`kibitz profile draft`

```bash
$K profile draft <owner/name>                            # 部署主机：写进接入工作区
kibitz profile draft <owner/name> --profiles-dir <目录>  # 本机：写进指定的目录
```

命令只读 GitHub，不做任何写入。它读取仓库默认分支的当前提交，收集：

- 语言构成和构建清单（`pom.xml`、`package.json`、`*.csproj`、`go.mod` 等）；
- GitHub Actions workflow：每个 job 的 runner（展开 `matrix`）、触发方式、`run` 命令和 `setup-*` 步骤的参数；其他 CI 配置文件是否存在；
- 仓库现有的全部标签及说明；
- `AGENTS.md`、`GEMINI.md`、`CLAUDE.md` 和 `CONTRIBUTING` 是否存在；
- issue 模板以及每个模板自动加的标签。

读取方式：需要配置文件（App 凭据）。kibitzbot App 安装在这个仓库上时用该安装的 token；没有安装时，用配置里 `[github] public_read_installation` 指定的现有安装的 token 只读公开数据（见[运维](operations.md#没有安装-app-的公开仓库)）。两者都不满足时命令报错退出，不改用不带凭据的访问。没有安装 App 的私有仓库读不到。

它在 profile 目录（默认是配置里的 `profiles_dir`，没有配置文件时是 `./profiles`）写出三个文件：

| 文件 | 内容 |
|---|---|
| `<owner>/<name>.yaml` | profile 草稿 |
| `<owner>/<name>.facts.md` | 事实报告：上面收集到的全部事实，注明读取方式和提交 SHA |
| `images/<name>/Dockerfile` | Exec 镜像骨架：只含 shell、git、ripgrep 和 Python 的静态分析镜像，注释里列出要补的工具链。同名目录已存在时保留原样 |

profile 或事实报告已存在时命令拒绝执行，不覆盖。同一个提交上重复运行，输出逐字节相同。

草稿只写确定的内容：`write_stage: shadow`、`pr_review: false`，`reply_language`、`triage_maintainer_issues`、`phase_models` 写默认值。不能从事实推出的项标为 `PENDING`，并且故意让草稿无法通过核对：

- 不写 `reproduction_platforms`；
- `label_map` 留空（`{}`）。

事实报告是补全草稿的依据，不会被服务加载。接入完成后可以删掉，或者留在别处备查。

### 2. 补全草稿

按下表处理每一项。“问运营者”的项，agent 可以根据事实报告提出建议，但要运营者确认后才写入。

| 项 | 谁决定 | 怎么补 |
|---|---|---|
| `label_map` | 问运营者 | 9 个键逐一映射到事实报告里列出的已有标签，或者写 `null`。见下方的映射原则 |
| `reproduction_platforms` | 问运营者 | 项目的 issue 通常需要在哪些平台上复现。事实报告里 CI runner 的操作系统可以参考，但 CI 跑在哪里不等于 issue 出现在哪里 |
| Exec 镜像 | agent 补全，运营者审核出网 | 按构建清单和 CI 的 `setup-*` 步骤把工具链加进骨架；构建要下载依赖时写 `egress.txt`。`egress.txt` 决定沙箱能访问哪些主机，属于运营方的信任边界，新增主机要经运营者同意。项目没有可执行平台时，保留静态分析镜像即可 |
| `build_hints` | agent | 从 CI 的 `run` 命令、仓库的 `AGENTS.md` 或 `CONTRIBUTING` 里摘出构建、测试、快速验证的命令，以及运行条件（例如需要显示器、需要关闭格式检查）。只写 Exec container 里能用的命令；镜像里没有的工具链要写明 |
| `write_stage` | 保持 `shadow` | 接入时一律从 `shadow` 开始。之后开放到哪个阶段由运营者决定 |
| `triage_maintainer_issues` | 问运营者 | 默认 `false` |
| `reply_language` | 问运营者 | 默认跟随 issue 的语言 |
| `phase_models` | 问运营者 | 默认不覆盖 |

**标签映射的原则**

- 只用仓库里已有的标签。仓库没有合适的标签时写 `null`，不要求维护者新建。
- 多个键可以映射到同一个标签，例如仓库没有单独的提案标签时，`proposal` 和 `enhancement` 都映射到 `enhancement`。Replay 的一致率在标签空间里比较：bot 按这张表会打的标签和 issue 实际带的已映射标签是否一致；没有任何已映射标签的 issue 不计入。
- 只映射表示 issue 类型或状态的标签。平台、模块、优先级和维护流程类的标签（例如 `windows`、`ready-for-agent`、`good first issue`）不放进 `label_map`，bot 也不打这类附加标签。
- 留意 issue 模板自动加的标签（事实报告的“Issue templates”一节）：这类标签是报告者选模板时加上的，不一定是维护者分诊的结论，会影响 Replay 打分的参照。

### 3. 核对

```bash
$K profile validate
```

全部 `ok` 才能继续。项目有自己的 Exec 镜像时，在本机构建一次，确认 `Dockerfile` 能构建成功：

```bash
docker build profiles/images/<镜像名>
```

### 4. Replay 冒烟

启用 Shadow mode 之前，用这个 profile 对仓库里**至少 5 个已关闭的 issue** 跑 Replay。Replay 在指定的历史提交上重跑分诊，在标签空间里比较 bot 按 `label_map` 会打的标签和 issue 实际带的标签，并对照 issue 的实际结局打分，不写入目标仓库，也不产生 Draft。冒烟没通过时，回到第 2 步调整 profile 或镜像，重新核对，再用 `--again` 把全部样本重跑一遍（见下）。

```bash
sudo -u kibitz chmod -R go-w $S/profiles/images/<镜像名>  # profile 有自己的镜像目录时
$K index sync <owner/name>              # 第一次是回填：把仓库的历史 issue 收进工作区的索引
sudo systemctl stop kibitz.service      # 跑冒烟时停服务
$K replay run <owner/name> <number> <number> <number> <number> <number>
$K replay report <owner/name>
```

冒烟通过后，**服务保持停着**，直接做第 5 步：先把 profile 装进服务的 `profiles_dir`，再启动服务。

- 第 5 步部署的镜像目录没有组和其他人的写权限，所以冒烟之前先在工作区同样去掉，冒烟构建和部署后构建用的输入才一致。这一步要在第一次冒烟之前做：镜像标签只按文件内容计算，权限变了不会重新构建。已经用带写权限的输入构建过时（第 5 步的核对会因此报错），去掉写权限后还要删掉这个镜像再重跑冒烟：`docker image ls kibitz-<镜像名>` 列出它的标签，`docker image rm kibitz-<镜像名>:<标签>` 删掉（两条都以 `sudo -u kibitz env DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock` 开头执行；`kibitz` 是 `[runner] prefix` 的默认值，配置了别的前缀时换成它）。
- Replay 只从本地 issue 索引选样本，索引里没有的 issue 列为排除（`not in the issue index`），所以先同步索引。索引的保留和对账见[运维](operations.md#issue-索引)。
- **通过的标准**：报告第二行的 `<n> evaluated on both versions` 至少为 5。一个样本算进去，要求它修复前、修复后两个版本在当前选定的提交上最新的结果都成功；当前版本失败、还在排队（例如被 Quota reserve 挡住）或者还没有结果的样本都不算。
- 有版本失败时，再执行一次同样的 `replay run`：失败的版本会重新入队，已经成功的不重跑。重跑成功后这个样本就算进去，明细里仍列出早先失败的那次，只作参考，不影响是否通过。命令的细节见[开发与测试](development.md#replay)。
- 回到第 2 步调整过 profile 或镜像之后，各版本的最新结果还是旧配置下跑出来的。不加 `--again` 时，最新结果成功的版本不会重跑，旧结果照样计入，可能凑满 5 个。所以调整之后在同样的命令末尾加 `--again`，把全部样本重跑一遍：`$K replay run <owner/name> <number> … --again`。通过的标准只看这次重跑之后的结果；重跑中有版本失败时，再执行一次不带 `--again` 的同样命令，失败的版本会重新入队。
- 冒烟没跑完或没通过时，也可以先 `sudo systemctl start kibitz.service`，下次再停服务接着跑，但有代价。服务启动后马上处理库里已收到、还没路由的投递，这时新 profile 还不在服务的 `profiles_dir` 里，这个仓库的投递都记为 `ignored: no profile`，算已处理，以后启用、重投都不会再处理它们（同一个投递只处理一次）。启用后，这些 issue 里需要分诊的要用 `kibitz retry <owner/name>#<n>` 补。冒烟期间先停服务，就是为了不在这时启动它。

**停机期间的投递**：服务停着时，GitHub 发来的投递都会失败（主机的 openresty 连不上服务，返回 502），GitHub 不会自动重投，这段时间新开的 issue 和新评论都不会被分诊。冒烟占用的就是这段停机时间，所以挑接入的各仓库都不太活跃的时段做。冒烟结束、服务重新启动之后，到 App 设置页的 Advanced → Recent Deliveries 里，把停机期间失败的投递逐个 Redeliver；也可以用 `kibitz webhook deliveries` 列出状态码不是 202 的投递，再对每个运行 `kibitz webhook redeliver <编号>`。重投的投递沿用原来的 `X-GitHub-Delivery`。kibitzbot 收到投递、验签通过后，先按这个值把投递存进状态库（这个值是主键，存过的投递不会被删），存过的再到达时直接返回 200 `duplicate delivery`，不会再处理一次；所以多点了一次 Redeliver，或者重投了一个其实已经收到的投递，都不会造成重复分诊。

### 5. 启用 Shadow mode

1. 在 kibitzbot App 的安装设置里把这个仓库加入可访问的仓库（私有仓库在第 1 步之前就要加入，否则读不到）。
2. 把 profile 和镜像定义合入 kibitzbot 仓库，再由 root 装进服务的 `profiles_dir`，然后启动服务（profile 在服务启动时加载）。权限与已有的一致：profile 文件和它所在的目录归 root、组 `kibitz`，文件 0640、目录 0750；镜像定义归 root、组 `kibitz`，权限位与冒烟时工作区里的相同，组和其他人都没有写权限（见下）。工作区归 `kibitz`、权限 0700，所以路径都写在 `sudo sh -c` 里面，由 root 去读，不靠调用者的 shell 展开。先装 profile：

   ```bash
   sudo sh -c 'set -e
   S=/var/lib/kibitz/onboarding/profiles D=/etc/kibitz/profiles
   install -d -o root -g kibitz -m 0750 "$D/<owner>"
   install -o root -g kibitz -m 0640 "$S/<owner>/<name>.yaml" "$D/<owner>/"'
   ```

   profile 有自己的镜像目录时，再把整个目录原样复制过去。服务构建时用的是目录里的全部文件，包括点文件（如 `.dockerignore`）和子目录，镜像标签也按全部文件的内容计算，所以要复制整个目录。Docker 的 `COPY` 会把构建上下文里的权限位带进镜像，复制进去的文件归 root；Exec 镜像按约定以 uid 10001 运行，Dockerfile 在 `USER 10001` 之后执行的脚本要靠 other 的执行位。所以复制时保留工作区的权限位（第 4 步已经去掉了组和其他人的写权限），只把属主改成 root、组 `kibitz`，不统一改成 0640/0750。外层的 `profiles_dir` 是 root:kibitz 0750，其他用户进不来，镜像目录里留着读和执行位不会因此暴露。部署目录里已经有同名的镜像目录时，命令拒绝覆盖；更新已有镜像时，先把旧目录移出 `profiles_dir`：

   ```bash
   sudo sh -c 'set -e
   S=/var/lib/kibitz/onboarding/profiles D=/etc/kibitz/profiles I=<镜像名>
   [ -d "$D/images" ] || install -d -o root -g kibitz -m 0750 "$D/images"
   test ! -e "$D/images/$I" || { echo "$D/images/$I already exists" >&2; exit 1; }
   [ -z "$(find "$S/images/$I" -perm /022 -print)" ] \
     || { echo "$S/images/$I is group or other writable: chmod -R go-w it and run the smoke test again" >&2; exit 1; }
   cp -rT --preserve=mode "$S/images/$I" "$D/images/$I"
   chown -R root:kibitz "$D/images/$I"
   diff -r "$S/images/$I" "$D/images/$I"
   modes() { find "$1" -printf "%P %M\n" | sort; }
   [ "$(modes "$S/images/$I")" = "$(modes "$D/images/$I")" ] \
     || { echo "permissions differ" >&2; exit 1; }
   [ -z "$(find "$D/images/$I" \( ! -perm -040 -o -type d ! -perm -010 \) -print)" ] \
     || { echo "group kibitz cannot read everything" >&2; exit 1; }'
   ```

   命令正常结束、没有输出，说明部署目录和冒烟时工作区的构建输入一致：工作区的镜像目录里还有组或其他人可写的文件或目录时，命令在复制之前报错退出，因为冒烟用的输入和部署后的不一样，这时按第 4 步去掉写权限、重跑冒烟后再部署；`diff -r` 核对内容；`modes` 逐个比较两边文件和目录的权限，有一处不同就报错，因为 `diff -r` 和镜像标签都不看权限位。最后一步确认服务（组 `kibitz`）能读到每个文件、进入每个目录；工作区里有只给属主的文件时，先在工作区放开组的读权限再部署。然后启动服务（服务已经在运行时，改用 `restart`）：

   ```bash
   sudo systemctl start kibitz.service
   ```

   事实报告（`.facts.md`）不用装。冒烟期间服务一直停着的话，停服务前已经收下、还没路由的这个仓库的投递，在这次启动时按已启用的 profile 处理一次，不需要 `retry`。冒烟没完成时启动过服务、或者启用之前服务已经处理过的这个仓库的投递，都记为 `ignored: no profile`，重投也不会再处理（同一个投递只处理一次）；这些 issue 里需要分诊的，用 `kibitz retry <owner/name>#<n>` 排一次。
3. `kibitz status` 里能看到这个仓库，写入阶段为 `shadow`。

此后这个仓库的分诊结果都以 Draft 的形式发到 shadow 仓库，由运营者评审，见[运维](operations.md#shadow-mode)。提高写入阶段之前要先达到[升档门槛](operations.md#升档门槛)，是否以及何时提高由运营者决定。

## 已接入的仓库

| 仓库 | 复现平台 | Exec 镜像 | 写入阶段 | 说明 |
|---|---|---|---|---|
| `qiyi71w/kibitzbot-sandbox` | linux | `python:3.12-slim` | shadow | 受控冒烟用的私有测试仓库 |
| `qiyi71w/readboard` | windows | `images/readboard/`（静态分析） | comments | Windows 桌面程序。v1 不能在 Windows 上执行命令，所以只做 Classification，需要复现的 issue 得到“当前平台无法复现”的报告。Classification 用 `gemini-4-hydrogen-high` |
| `wimi321/lizzieyzy-next` | windows | `images/lizzieyzy-next/`（JDK 21、Maven、Xvfb） | shadow | App 没有安装在这个仓库上，v1 只用于 Replay。复现平台写成 windows，Replay 因此只跑 Classification，不跑复现。Classification 用 `gemini-4-hydrogen-high` |
