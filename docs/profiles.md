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
| `write_stage` | 是 | 写入阶段：`shadow` 或 `publish`，见[运维](operations.md#写入阶段) |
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

接入分五步：收集事实、补全草稿、核对、Replay 冒烟、启用 Shadow mode。前四步不停服务：冒烟样本由服务在实时任务之间执行，GitHub 的投递照常送达；第 5 步启用时重启一次服务，profile 在启动时加载。

**在部署主机上接入**：命令都在服务的配置上运行，用的是服务的状态库和运行锁。新 profile 在启用之前不装进服务的 `profiles_dir`（`/etc/kibitz/profiles`），服务不加载它，新仓库在启用之前也就不会被分诊。冒烟用一个候选目录：布局与 `profiles_dir` 相同（profile YAML 加 `images/<镜像名>/`），只交给 `kibitz replay run --candidate` 使用，见[架构](architecture.md#候选-profile-的-replay-任务)。草稿在归 `kibitz` 的草稿目录里写和改，每次改完装进候选目录（第 3 步）。草稿目录归服务账号，root 不在里面读写：root 跟着其中的符号链接，可能读到或改动别处的文件。准备这两个目录：

```bash
W=/var/lib/kibitz/onboarding   # 草稿目录：归 kibitz，用 sudo -u kibitz 编辑
C=/etc/kibitz/candidate        # 候选目录：归 root，组 kibitz
sudo -u kibitz install -d -m 0700 $W
sudo install -d -o root -g kibitz -m 0750 $C
K="sudo -u kibitz env KIBITZ_CONFIG=/etc/kibitz/kibitz.toml DOCKER_HOST=unix:///srv/kibitz-run/run/docker.sock \
  DOCKER_CONFIG=/var/lib/kibitz/docker /opt/kibitzbot/current/.venv/bin/kibitz"
```

- 候选目录是信任边界（[ADR 0005](adr/0005-project-profiles-live-in-kibitzbot.md)）：服务按它构建并运行 Exec 镜像。目录本身、到 profile 文件为止的每一级目录和 profile 文件，以及 `images/`、profile 用到的镜像定义目录和其中的全部文件，都要归 root、组和其他人没有写权限、不是符号链接，否则 `replay run --candidate` 拒绝排队并指出是哪个路径。服务（组 `kibitz`）要能读到它们。
- 冒烟任务写进服务的队列：实时任务优先，一次只跑一个，正在跑的任务不会被打断。服务没在运行时，`replay run` 自己跑队列。
- 冒烟结果在 `replay report` 里按候选单独列出，不计入[升档门槛](operations.md#升档门槛)。
- 候选任务没跑完时，它们用到的候选镜像在每日清理中保留。

### 1. 收集事实：`kibitz profile draft`

```bash
$K profile draft <owner/name> --profiles-dir $W           # 部署主机：写进草稿目录
kibitz profile draft <owner/name> --profiles-dir <目录>  # 本机：写进指定的目录
```

命令只读 GitHub，不做任何写入。它读取仓库默认分支的当前提交，收集：

- 语言构成和构建清单（`pom.xml`、`package.json`、`*.csproj`、`go.mod` 等）；
- GitHub Actions workflow：每个 job 的 runner（展开 `matrix`）、触发方式、`run` 命令和 `setup-*` 步骤的参数；其他 CI 配置文件是否存在；
- 仓库现有的全部标签及说明；
- `AGENTS.md`、`GEMINI.md`、`CLAUDE.md` 和 `CONTRIBUTING` 是否存在；
- issue 模板以及每个模板自动加的标签。

读取方式：需要配置文件（App 凭据）。kibitzbot App 安装在这个仓库上时用该安装的 token；没有安装时，用配置里 `[github] public_read_installation` 指定的现有安装的 token 只读公开数据（见[运维](operations.md#没有安装-app-的公开仓库)）。两者都不满足时命令报错退出，不改用不带凭据的访问。没有安装 App 的私有仓库读不到。

它在 profile 目录（默认是配置里的 `profiles_dir`，没有配置文件时是 `./profiles`）写出下面三个文件。部署主机上要加 `--profiles-dir $W`，因为配置里的 `profiles_dir` 是服务加载的目录：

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
| `write_stage` | 保持 `shadow` | 接入时一律从 `shadow` 开始。之后是否调到 `publish` 由运营者决定 |
| `triage_maintainer_issues` | 问运营者 | 默认 `false` |
| `reply_language` | 问运营者 | 默认跟随 issue 的语言 |
| `phase_models` | 问运营者 | 默认不覆盖 |

**标签映射的原则**

- 只用仓库里已有的标签。仓库没有合适的标签时写 `null`，不要求维护者新建。
- 多个键可以映射到同一个标签，例如仓库没有单独的提案标签时，`proposal` 和 `enhancement` 都映射到 `enhancement`。Replay 的一致率在标签空间里比较：bot 按这张表会打的标签和 issue 实际带的已映射标签是否一致；没有任何已映射标签的 issue 不计入。
- 只映射表示 issue 类型或状态的标签。平台、模块、优先级和维护流程类的标签（例如 `windows`、`ready-for-agent`、`good first issue`）不放进 `label_map`，bot 也不打这类附加标签。
- 留意 issue 模板自动加的标签（事实报告的“Issue templates”一节）：这类标签是报告者选模板时加上的，不一定是维护者分诊的结论，会影响 Replay 打分的参照。

### 3. 核对

每次改完草稿，把它装进候选目录。草稿先由 `kibitz` 读进运营者自己的临时文件，读取成功后再由 root 从临时文件装进候选目录：root 不解析草稿目录里的路径，读取失败时候选目录保持原样。先装 profile：

```bash
(T=$(mktemp); trap 'rm -f "$T"' EXIT
sudo -u kibitz cat /var/lib/kibitz/onboarding/<owner>/<name>.yaml > "$T" && sudo sh -c 'set -e
C=/etc/kibitz/candidate
install -d -o root -g kibitz -m 0750 "$C/<owner>"
install -o root -g kibitz -m 0640 "$1" "$C/<owner>/<name>.yaml"' sh "$T")
```

profile 有自己的镜像目录时，再把候选目录里的整个镜像目录换成草稿里的这一份。`tar -h` 以 `kibitz` 的身份打包，把符号链接换成它指向的文件内容，有文件读不了时整条命令失败。root 把包解到候选目录里只有 root 能进的暂存目录，确认里面只有普通文件和目录、整理好所有者和权限之后，才换下旧的镜像目录：

```bash
(T=$(mktemp); trap 'rm -f "$T"' EXIT
sudo -u kibitz tar -C /var/lib/kibitz/onboarding/images -chf - <镜像名> > "$T" && sudo sh -c 'set -e
C=/etc/kibitz/candidate I=<镜像名>
install -d -o root -g kibitz -m 0750 "$C/images"
S=$(mktemp -d "$C/images/.new-XXXXXX")
trap "rm -rf \"$S\"" EXIT
tar -C "$S" -xpf "$1" --no-same-owner "$I"
[ -z "$(find "$S/$I" ! -type f ! -type d -print)" ] \
  || { echo "$I: only regular files and directories are allowed" >&2; exit 1; }
chown -R root:kibitz "$S/$I"
chmod -R a-st,go-w,g+rX "$S/$I"
rm -rf "$C/images/$I"
mv "$S/$I" "$C/images/$I"' sh "$T")
```

服务构建时用的是目录里的全部文件，包括点文件（如 `.dockerignore`）和子目录，镜像标签也按全部文件的内容计算，所以要复制整个目录。Docker 的 `COPY` 会把构建上下文里的权限位带进镜像，复制进去的文件归 root；Exec 镜像按约定以 uid 10001 运行，Dockerfile 在 `USER 10001` 之后执行的脚本要靠 other 的执行位。所以复制时保留草稿的权限位，只去掉 setuid、setgid、粘滞位和组与其他人的写权限、让组 `kibitz` 能读，不统一改成 0640/0750。第 5 步部署时原样保留这些权限位，冒烟构建和部署后构建用的输入就一致。

然后核对：

```bash
$K profile validate --profiles-dir $C
```

全部 `ok` 才能继续。项目有自己的 Exec 镜像时，在本机构建一次，确认 `Dockerfile` 能构建成功：

```bash
docker build profiles/images/<镜像名>
```

### 4. Replay 冒烟

启用 Shadow mode 之前，用候选 profile 对仓库里**至少 5 个已关闭的 issue** 跑 Replay。Replay 在指定的历史提交上重跑分诊，在标签空间里比较 bot 按 `label_map` 会打的标签和 issue 实际带的标签，并对照 issue 的实际结局打分，不写入目标仓库，也不产生 Draft。冒烟没通过时，回到第 2 步调整 profile 或镜像，按第 3 步装进候选目录、核对，再执行同样的 `replay run`（见下）。

```bash
$K index sync <owner/name>    # 第一次是回填：把仓库的历史 issue 收进服务的索引
$K replay run <owner/name> <number> <number> <number> <number> <number> --candidate $C
$K replay report <owner/name>
```

- `index sync` 在服务的配置上执行。Replay 只从本地 issue 索引选样本，索引里没有的 issue 列为排除（`not in the issue index`），所以先同步。服务只为已加载 profile 的仓库对账索引，新仓库在启用之前要手动同步，启用之后由服务接着对账。索引的保留和对账见[运维](operations.md#issue-索引)。
- `replay run` 先打印候选 profile 的路径和 SHA-256 摘要，以及镜像定义的内容摘要（profile 直接写镜像名时是 `used as is`），摘要都取前 12 位；排好任务后提示 `queued; the running serve will execute the jobs`：任务由服务执行，命令随即结束。
- **通过的标准**：`replay report` 里这个候选的一节，标题为 `Replay report: <owner/name> (candidate profile sha256 <profile 摘要>, Exec image definition sha256 <镜像定义摘要>; not counted toward the stage gate)`（直接写镜像名时是 `Exec image used as is`），两个摘要都与 `replay run` 打印的相同。只改镜像定义时 profile 摘要不变，之前的候选一节还在，要靠镜像定义摘要分辨。这一节第二行的 `<n> evaluated on both versions` 至少为 5。一个样本算进去，要求它修复前、修复后两个版本在当前选定的提交上最新的结果都成功；当前版本失败、还在排队（例如在等实时任务或被 Quota reserve 挡住）或者还没有结果的样本都不算。
- 有版本失败时，再执行一次同样的 `replay run`：失败的版本会重新入队，已经成功的不重跑。重跑成功后这个样本就算进去，明细里仍列出早先失败的那次，只作参考，不影响是否通过。命令的细节见[开发与测试](development.md#replay)。
- 回到第 2 步调整过 profile 或镜像定义之后，候选的内容摘要变了，就是一个新的候选：同样的 `replay run` 按新内容把全部样本重新排队，不需要 `--again`；报告为它另列一节，通过的标准只看这一节。还排着的旧候选任务照样执行，其中镜像定义的内容已经变了的，以对应的原因失败。
- `--again` 只在候选内容没变、又要重跑全部样本时用（例如服务升级了阶段提示词或 agy）。这时报告在新排的任务跑完之前，仍按上一次的结果计分。`replay run` 为每个样本打印它排进队列的任务编号（`queued jobs <编号>, <编号>`）；等这些任务在报告这一节的明细里都有了结果（不再显示 `queued` 或 `running`），再执行一次 `replay report`，按上面的标准判断。
- 冒烟期间新仓库不会被分诊。App 已经安装在这个仓库上时，GitHub 照常投递，服务处理这个仓库的投递时都记为 `ignored: no profile`，算已处理，以后启用、重投都不会再处理它们（同一个投递只处理一次）。这段时间新开、需要分诊的 issue，启用后用 `kibitz retry` 补（第 5 步）。

### 5. 启用 Shadow mode

1. 在 kibitzbot App 的安装设置里把这个仓库加入可访问的仓库（私有仓库在第 1 步之前就要加入，否则读不到）。
2. 把 profile 和镜像定义合入 kibitzbot 仓库，再由 root 从候选目录装进服务的 `profiles_dir`，然后重启服务（profile 在服务启动时加载）。权限与已有的一致：profile 文件和它所在的目录归 root、组 `kibitz`，文件 0640、目录 0750；镜像定义归 root、组 `kibitz`，权限位与候选目录里的相同（第 3 步）。下面改动 `profiles_dir` 或启动服务的命令都先锁住 `profiles_dir`（`flock`），拿不到锁就直接失败（`flock -n` 不打印提示，退出码为 1），所以部署、恢复和启动服务不会互相穿插。profile 没有自己的镜像目录时，装好 profile 再重启服务；还有没收尾的镜像部署（见下文）时，命令不做任何事就退出：

   ```bash
   sudo flock -n /etc/kibitz/profiles sh -c 'set -e
   C=/etc/kibitz/candidate D=/etc/kibitz/profiles
   for x in "$D"/.new-*; do
     case "$x" in "$D/.new-*"|*.done) ;; *) echo "$x: unfinished deployment" >&2; exit 1 ;; esac
   done
   install -d -o root -g kibitz -m 0750 "$D/<owner>"
   install -o root -g kibitz -m 0640 "$C/<owner>/<name>.yaml" "$D/<owner>/"
   systemctl enable kibitz.service
   systemctl restart kibitz.service'
   ```

   这条命令可以重复执行：没有正常结束时，再执行一次。

   profile 有自己的镜像目录时，用下面一条命令把 profile 和整个镜像目录一起装上，镜像目录保留权限位。外层的 `profiles_dir` 是 root:kibitz 0750，其他用户进不来，镜像目录里留着读和执行位不会因此暴露。服务在每个阶段开始时才从 `profiles_dir/images/<镜像名>/` 读镜像定义，profile 则在服务启动时读。所以命令先把镜像目录和 profile 一起复制到 `profiles_dir` 下只有 root 能进的暂存目录（不在 `images/` 里）并核对镜像目录；核对通过后停用并停下服务（`systemctl disable --now`），拿到运行锁（服务停着时 `kibitz retry` 这类命令会自己执行队列，锁在别人手里时它们只排队；有命令正在执行队列时，这里等它跑完），从暂存目录换上镜像目录和 profile，删掉暂存目录，放开锁，再启用并启动服务。这样阶段只会看到换之前或换之后的完整定义，新的 profile 也只在它的镜像目录就位之后才加载；服务停用期间主机重启，它也不会在换到一半时自己启动。这次启动就是本步需要的重启。

   - `images/` 下已经有同名目录时，命令默认拒绝覆盖：镜像名默认取仓库名，别的项目可能在用同名镜像。确实要更新这个项目自己的镜像时，把 `R=no` 改成 `R=yes`，旧目录在服务停下之后才换下。停服之后、拿到运行锁时才出现同名目录的（例如期间有人装了别的项目的同名镜像），命令报错 `appeared meanwhile` 退出，什么都没有换：服务保持停用、暂存目录留着，按下文退回即可，那个同名目录原样保留。
   - `L` 是运行锁，即服务配置里 `database` 的路径加上 `.lock`；按[安装](install.md)的配置是 `/var/lib/kibitz/kibitz.db.lock`。找不到这个文件时命令在停服之前退出。
   - 另一次部署锁着 `profiles_dir` 时，命令报错 `another deployment is running` 并退出。`profiles_dir` 下还有没收尾的暂存目录（`.new-` 开头、不以 `.done` 结尾）时，命令同样在做任何事之前退出，所以同一时刻最多只有一次部署的暂存目录：先按下文把那次部署做完或退回。
   - 从开始执行到服务重新启动，不要运行 `kibitz retry`、`kibitz replay run`：这两个命令在拿锁之前就读入了 profile，跨过这次部署再执行时会用旧 profile 配新镜像。

   ```bash
   sudo sh -c 'set -e
   C=/etc/kibitz/candidate D=/etc/kibitz/profiles I=<镜像名> R=no L=/var/lib/kibitz/kibitz.db.lock
   [ -e "$L" ] || { echo "$L not found" >&2; exit 1; }
   exec 8<"$D"
   flock -n 8 || { echo "another deployment is running" >&2; exit 1; }
   for x in "$D"/.new-*; do
     case "$x" in "$D/.new-*"|*.done) ;; *) echo "$x: unfinished deployment" >&2; exit 1 ;; esac
   done
   [ ! -e "$D/images/$I" ] || [ "$R" = yes ] \
     || { echo "$D/images/$I already exists; set R=yes to replace it" >&2; exit 1; }
   [ -z "$(find "$C/images/$I" -perm /022 -print)" ] \
     || { echo "$C/images/$I is group or other writable" >&2; exit 1; }
   S=$(mktemp -d "$D/.new-XXXXXX")
   drop() { mv "$S" "$S.done" && rm -rf "$S.done"; }
   trap drop EXIT
   cp -rT --preserve=mode "$C/images/$I" "$S/new"
   chown -R root:kibitz "$S/new"
   install -o root -g kibitz -m 0640 "$C/<owner>/<name>.yaml" "$S/profile.yaml"
   diff -r "$C/images/$I" "$S/new"
   modes() { find "$1" -printf "%P %M\n" | sort; }
   [ "$(modes "$C/images/$I")" = "$(modes "$S/new")" ] \
     || { echo "permissions differ" >&2; exit 1; }
   [ -z "$(find "$S/new" \( ! -perm -040 -o -type d ! -perm -010 \) -print)" ] \
     || { echo "group kibitz cannot read everything" >&2; exit 1; }
   /opt/kibitzbot/current/.venv/bin/python -I -c "import sys, pathlib, kibitzbot.profiles as p; \
   e = p.load_profile(pathlib.Path(sys.argv[1])).exec_image; sys.exit(e != sys.argv[2] and repr(e))" \
     "$S/profile.yaml" "$I" || { echo "<owner>/<name>.yaml does not use image $I" >&2; exit 1; }
   systemctl disable --now kibitz.service
   echo "$I <owner>/<name> $R" > "$S/target.new"
   mv "$S/target.new" "$S/target"
   trap - EXIT
   exec 9<"$L"
   flock 9
   if [ -e "$D/images/$I" ] && [ "$R" != yes ]; then
     echo "$D/images/$I appeared meanwhile; roll this deployment back" >&2; exit 1
   fi
   install -d -o root -g kibitz -m 0750 "$D/images" "$D/<owner>"
   [ ! -e "$D/images/$I" ] || mv "$D/images/$I" "$S/old"
   mv "$S/new" "$D/images/$I"
   install -o root -g kibitz -m 0640 "$S/profile.yaml" "$D/<owner>/<name>.yaml"
   drop
   exec 9<&-
   systemctl enable --now kibitz.service'
   ```

   命令正常结束、没有输出，说明部署的镜像目录和冒烟时候选目录的构建输入一致，也没有组和其他人的写权限，profile 引用的也正是这个镜像：`diff -r` 核对内容；`modes` 逐个比较两边文件和目录的权限，有一处不同就报错，因为 `diff -r` 和镜像标签都不看权限位；之后一步确认服务（组 `kibitz`）能读到每个文件、进入每个目录；最后用服务自己的 Python 环境和 profile 解析读出暂存 profile 的 `exec_image`，原样与 `I` 比较，不同时先输出读到的镜像名，再报错 `does not use image …`。这种情况出现在 `I` 填错，或者复制镜像目录之后、复制 profile 之前有人刷新了候选目录、新 profile 引用了别的镜像时；不核对的话，服务会以引用未部署镜像的 profile 启动，把那个名字当成镜像引用直接使用。`-I` 让 Python 只加载服务环境里的模块，不读当前目录和 `PYTHON*` 环境变量，在哪个目录执行都一样。核对没通过时，命令在停服务之前退出并删掉暂存目录，profile、部署中的镜像目录和服务都不受影响。暂存目录里的 `profile.yaml` 是和镜像目录同时从候选目录取出的 profile，换上的就是这一份，之后候选目录再改也不影响这次部署。停服之后，暂存目录里的 `target` 记下这次部署的镜像名、profile 和 `R`，下面的恢复命令据此确认暂存目录属于哪次部署。删除暂存目录时先在原名后加上 `.done` 再删；删到一半被打断时，暂存目录已经不在，只留下一个 `.done` 结尾的目录，直接 `rm -rf` 掉即可。

   部署命令没有正常结束（报错退出、被打断，或者中途主机重启）时，服务可能停用着。下面两条命令用来收尾。启动命令只在没有未收尾的暂存目录时启用并启动服务：

   ```bash
   sudo flock -n /etc/kibitz/profiles sh -c 'D=/etc/kibitz/profiles
   for x in "$D"/.new-*; do
     case "$x" in "$D/.new-*"|*.done) ;; *) echo "$x: unfinished deployment" >&2; exit 1 ;; esac
   done
   systemctl enable --now kibitz.service'
   ```

   检查命令对比候选目录和部署目录，输出 `deployed`（镜像目录的内容和权限、profile 都与候选目录相同，部署的 profile 引用的也是 `I`）或 `not deployed`：

   ```bash
   sudo sh -c 'C=/etc/kibitz/candidate D=/etc/kibitz/profiles I=<镜像名>
   modes() { find "$1" -printf "%P %M\n" | sort; }
   if diff -r "$C/images/$I" "$D/images/$I" >/dev/null 2>&1 \
     && [ "$(modes "$C/images/$I")" = "$(modes "$D/images/$I")" ] \
     && cmp -s "$C/<owner>/<name>.yaml" "$D/<owner>/<name>.yaml" \
     && /opt/kibitzbot/current/.venv/bin/python -I -c "import sys, pathlib, kibitzbot.profiles as p; \
   sys.exit(p.load_profile(pathlib.Path(sys.argv[1])).exec_image != sys.argv[2])" \
       "$D/<owner>/<name>.yaml" "$I" 2>/dev/null
   then echo deployed; else echo "not deployed"; fi'
   ```

   先看 `profiles_dir` 下有没有暂存目录（`.new-` 开头、不以 `.done` 结尾）：

   - 没有：profile 和镜像目录要么还是部署之前的样子，要么已经整套换好，不会只换了一半。执行启动命令，再执行检查命令：`deployed` 就是部署已经完成；`not deployed` 就按报错处理好原因后重新部署。`R=no` 时报 `already exists`，说明 `images/` 下的同名目录在这次部署之前就有，不是这次部署装上的：按上面第一条决定改用 `R=yes`（它是这个项目自己的旧镜像）还是换一个镜像名（它属于别的项目）。
   - 有，但里面没有 `target`：命令停在写下 `target` 之前，什么都没有换。执行 `sudo flock -n /etc/kibitz/profiles sh -ec 'case "$1" in /etc/kibitz/profiles/.new-??????) ;; *) exit 1 ;; esac; test -d "$1"; test ! -e "$1/target"; rm -rf "$1"' - <暂存目录>` 删掉它，再执行启动命令，然后重新部署。删除命令在锁里再确认一遍目录还在、没有 `target`：有部署或恢复正在运行，或者目录已经有了 `target`，它都直接失败，不删任何东西。
   - 有，里面也有 `target`：用下面的命令把部署做完，或者退回。

   有 `target` 的暂存目录里，核对过的新镜像目录还没换上时在 `new` 里，已经换下的旧镜像目录在 `old` 里，要装的 profile 是 `profile.yaml`；profile 在新镜像目录换上之后才装，恢复命令装的也是 `profile.yaml`，不再读候选目录，所以部署中断之后改过候选目录也不影响恢复。恢复完成、服务启动之前，不要运行 `kibitz retry`、`kibitz replay run` 这类会自己执行队列的命令。下面两条命令先拿部署锁，停用并停下服务，再拿运行锁，才移动目录和装 profile，成功之后才启用并启动服务；`I`、`<owner>/<name>`、`L` 与部署时相同，`S` 填留下的暂存目录。以下情况命令在改动任何东西之前退出：另一次部署或恢复正在运行；`S` 不是 `profiles_dir` 下的 `.new-` 暂存目录；`S` 的 `target` 记的不是这个镜像和 profile；新镜像还没换上、`images/` 下却有同名目录，而部署时没有设 `R=yes`。按报错处理好原因后，把部署做完：

   ```bash
   sudo flock -n /etc/kibitz/profiles sh -c 'set -e
   D=/etc/kibitz/profiles I=<镜像名> S=/etc/kibitz/profiles/.new-…
   L=/var/lib/kibitz/kibitz.db.lock
   case "$S" in "$D"/.new-??????) ;; *) echo "$S is not a staging directory" >&2; exit 1 ;; esac
   read -r i p r < "$S/target"
   [ "$i $p" = "$I <owner>/<name>" ] || { echo "$S stages $p with image $i" >&2; exit 1; }
   if [ -e "$S/new" ] && [ -e "$D/images/$I" ] && [ "$r" != yes ]; then
     echo "$D/images/$I exists and the deployment did not set R=yes" >&2; exit 1
   fi
   systemctl disable --now kibitz.service
   exec 9<"$L"
   flock 9
   install -d -o root -g kibitz -m 0750 "$D/images" "$D/<owner>"
   if [ -e "$S/new" ]; then
     [ ! -e "$D/images/$I" ] || mv "$D/images/$I" "$S/old"
     mv "$S/new" "$D/images/$I"
   fi
   install -o root -g kibitz -m 0640 "$S/profile.yaml" "$D/<owner>/<name>.yaml"
   mv "$S" "$S.done"
   rm -rf "$S.done"
   exec 9<&-
   systemctl enable --now kibitz.service'
   ```

   也可以退回原样，但只限 `new` 还在暂存目录里的时候：这时 profile 还没换，部署目录里只可能少了已经移进 `old` 的旧镜像目录。暂存目录还在而 `new` 不在了，说明新镜像目录已经换上，用上面的命令把部署做完。退回命令在把 `old` 移回之后、删掉暂存目录之前被打断时，`new` 仍在暂存目录里，两条命令都还能用：再执行退回命令就退回完成，执行上面的命令就把部署做完。

   ```bash
   sudo flock -n /etc/kibitz/profiles sh -c 'set -e
   D=/etc/kibitz/profiles I=<镜像名> S=/etc/kibitz/profiles/.new-…
   L=/var/lib/kibitz/kibitz.db.lock
   case "$S" in "$D"/.new-??????) ;; *) echo "$S is not a staging directory" >&2; exit 1 ;; esac
   read -r i p r < "$S/target"
   [ "$i $p" = "$I <owner>/<name>" ] || { echo "$S stages $p with image $i" >&2; exit 1; }
   test -e "$S/new" || { echo "the new image is in place: finish the deployment" >&2; exit 1; }
   systemctl disable --now kibitz.service
   exec 9<"$L"
   flock 9
   [ ! -e "$S/old" ] || mv "$S/old" "$D/images/$I"
   mv "$S" "$S.done"
   rm -rf "$S.done"
   exec 9<&-
   systemctl enable --now kibitz.service'
   ```

   这两条命令没有正常结束时：暂存目录还在，处理好报错的原因后再执行同一条命令（`new` 还在时也可以改为退回）；暂存目录已经不在，说明恢复已经做完，执行启动命令即可，起不来就按服务日志处理，不要再执行任何一条恢复命令。

   事实报告（`.facts.md`）不用装。重启时正在跑的任务被打断，服务启动后把它重新排进队列。服务在启用之前处理过的这个仓库的投递都记为 `ignored: no profile`，重投也不会再处理；重启时已经收到、还没处理的投递（例如服务正忙着跑任务时到达的），启动后按已启用的 profile 处理。所以重启之后，先等 `kibitz status` 的 `deliveries not yet routed` 变成 0：这时重启前收到的投递都已处理，按已启用的 profile 排了分诊的 issue 都出现在 issue 列表里。之后需要分诊、却没有列出的 issue，用 `kibitz retry <owner/name>#<n>` 排一次。
3. `kibitz status` 里能看到这个仓库，写入阶段为 `shadow`。

冒烟结果不计入升档门槛。要让这个项目计入门槛，启用之后用不带 `--candidate` 的 `replay run`，以已部署的 profile 跑样本。候选目录里这个项目的文件，等它的候选任务都跑完之后可以删掉。

此后这个仓库的分诊结果都以 Draft 的形式发到 shadow 仓库，由运营者评审，见[运维](operations.md#shadow-mode)。调到 `publish` 之前要先达到[升档门槛](operations.md#升档门槛)，是否以及何时调整由运营者决定。

## 试跑已接入项目的 profile 改动

改已接入项目的 profile 之前（例如调整标签映射或 Exec 镜像），可以先用候选目录对几个样本跑 Replay，不部署、不重启，服务照常运行。草稿目录、候选目录和 `$K` 与[接入](#接入一个仓库)时相同：

1. 把服务现有的 profile 复制进草稿目录：

   ```bash
   sudo -u kibitz sh -c 'set -e
   W=/var/lib/kibitz/onboarding D=/etc/kibitz/profiles
   mkdir -p -m 0700 "$W/<owner>"
   cp "$D/<owner>/<name>.yaml" "$W/<owner>/"'
   ```

   profile 用自己的镜像目录时，即使镜像不改也要把镜像目录一起复制：候选目录里没有 `images/<镜像名>/` 时，`exec_image` 会被当作镜像引用直接使用。

   ```bash
   sudo -u kibitz sh -c 'set -e
   W=/var/lib/kibitz/onboarding D=/etc/kibitz/profiles I=<镜像名>
   mkdir -p -m 0700 "$W/images"
   rm -rf "$W/images/$I"
   cp -rT --preserve=mode "$D/images/$I" "$W/images/$I"'
   ```

   这两步都以 `kibitz` 的身份执行：服务本来就能读 `profiles_dir`，复制出来的文件直接归 `kibitz`。

2. 在草稿里改，按第 3 步装进候选目录并核对。
3. 跑样本、看报告：

   ```bash
   $K replay run <owner/name> <number> … --candidate $C
   $K replay report <owner/name>
   ```

   报告先列已部署 profile 的一节，再按候选各列一节，可以逐项对比。候选结果不计入升档门槛，也不会顶替已部署 profile 在同一 issue、同一提交上的结果。
4. 满意后把改动合入 kibitzbot 仓库，按第 5 步的命令装进 `profiles_dir` 并重启服务；profile 有自己的镜像目录时用第 5 步那条一起装 profile 和镜像目录的命令，更新已部署的镜像目录要设 `R=yes`，旧镜像目录在服务停下之后才换下。已部署 profile 已有的 Replay 结果是改动之前跑出来的，要让升档门槛反映改动，用 `replay run … --again` 重跑这些样本。

## 已接入的仓库

| 仓库 | 复现平台 | Exec 镜像 | 写入阶段 | 说明 |
|---|---|---|---|---|
| `qiyi71w/kibitzbot-sandbox` | linux | `python:3.12-slim` | shadow | 受控冒烟用的私有测试仓库 |
| `qiyi71w/readboard` | windows | `images/readboard/`（静态分析） | publish | Windows 桌面程序。v1 不能在 Windows 上执行命令，所以只做 Classification，需要复现的 issue 得到“当前平台无法复现”的报告。Classification 用 `gemini-4-hydrogen-high` |
| `wimi321/lizzieyzy-next` | windows | `images/lizzieyzy-next/`（JDK 21、Maven、Xvfb） | shadow | App 没有安装在这个仓库上，v1 只用于 Replay。复现平台写成 windows，Replay 因此只跑 Classification，不跑复现。Classification 用 `gemini-4-hydrogen-high` |
