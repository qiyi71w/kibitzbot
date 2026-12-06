# 运维

## 配置

服务和 CLI 读取同一个 TOML 配置文件：`--config <path>`，或环境变量 `KIBITZ_CONFIG`，默认是当前目录的 `kibitz.toml`。相对路径相对于配置文件所在目录，`~` 展开为运行服务的用户的家目录。

```toml
database = "state/kibitz.db"          # SQLite 状态库；同目录下的 kibitz.db.lock 是运行锁
profiles_dir = "profiles"             # Project profile 目录（*.yaml）
clone_pool = "state/clones"           # 各仓库的 bare clone，按 <owner>/<name> 存放，见架构的 clone 池
# clone_remote = "https://github.com/{repo}.git"   # clone 池 fetch 的远端；不含 :// 时是本地路径
port = 8787                           # 只监听 127.0.0.1
poll_seconds = 30                     # 没有 webhook 唤醒时多久检查一次队列
explanation_limit = 2000              # 评论里 agent 撰写的每段文字最多保留的字符数
heartbeat_seconds = 300               # 心跳间隔，见[告警](#告警)

[github]
app_id = 123456
private_key_file = "~/.config/kibitzbot/github-app/private-key.pem"
webhook_secret_file = "~/.config/kibitzbot/github-app/webhook-secret"
# api_url = "https://api.github.com"
# app_slug = "kibitzbot"              # bot 账号为 <slug>[bot]，@<slug> 触发分诊
# public_read_installation = <安装 id>  # 读取没有安装 App 的公开仓库所用的现有安装，见下文

[shadow]
repo = "<owner>/kibitzbot-shadow"     # 接收 Draft 的私有仓库
operator = "<运营者的 GitHub 登录名>"   # 只有这个账号的回复算评审

[runner]
kind = "container"                    # Phase runner 的实现：container（真实）或 fake
state_dir = "state/runtime"           # 运行环境的状态目录：凭据存储、会话、共享缓存、运行记录
# container_runtime = "runsc"         # 两类容器的 OCI 运行时；省略时用 Docker daemon 的默认值
# prefix = "kibitz"                   # 容器、网络、卷、镜像的名字前缀：小写字母和数字，中间可用 . _ -；不合法时加载配置即报错
# shared_group = true                 # 服务和 Docker daemon 不是同一个用户时打开，见下文
# upstream_proxy = "http://10.0.2.2:3128"  # 两个出网代理的上游；省略时代理直接连目标主机
# [runner.print_timeouts]             # 每个阶段的 --print-timeout，单位秒
# classification = 900
# reproduction = 2700
# follow_up = 2700

[quota]
reader = "container"                  # 在 Harness container 里用运行环境的凭据存储读额度
# read_interval_seconds = 300         # 定时读额度的间隔
# 另一种读法（reader = "host"，默认）：在本机直接跑 agy，凭据文件放在 agy_home 里
# agy_home = "/srv/kibitz/quota-home"
# agy_command = ["agy"]

[alerts]
kuma_push_url_file = "~/.config/kibitzbot/kuma-push-url"   # Uptime Kuma push 地址所在的文件

[index]
# reconcile_hours = 6                 # issue 索引的对账间隔
# rate_floor = 1000                   # GitHub 剩余额度低于此数时暂停索引读取，等额度重置

[retention]
# session_days = 30                   # issue 关闭后保留 agy 会话文件的天数
# agy_log_days = 14                   # 运行记录里 agy 日志的保留天数
```

App 私钥、webhook secret 和 Kuma push 地址只存放在各自的文件里，权限 600，只有运行服务的用户能读；配置里只写位置。Kuma push 地址文件的权限不是 600（组或其他用户可读）时，服务拒绝启动。

`[quota]` 和 `[alerts]` 可以省略：没有 `[quota]` 时不读额度，受 Quota reserve 约束的运行一律不开跑，登录失效和额度耗尽也不会暂停队列；没有 `[alerts]` 时告警只写服务日志，不推送心跳。生产部署两者都要配置。

`[quota]` 有两种读法，读出的结果和登录失效的判定完全一样：

- `reader = "container"`：每次读额度起一个只跑 `agy usage --json` 的 Harness container，有自己的 internal 网络和出网代理，挂的是阶段运行使用的凭据存储。登录因此只存在一份，主机上没有 agy 的凭据文件。需要 `[runner] kind = "container"`，不接受 `agy_home` 和 `agy_command`。凭据存储为空时，agy 照常报告未登录，按登录失效处理；容器起不来时这次读数按 `runtime_error` 失败。
- `reader = "host"`（默认）：在本机以 `agy_home` 为 HOME 运行 `agy_command`。HOME 里要有 agy 的凭据文件（`.gemini/antigravity-cli/antigravity-oauth-token`），并且与阶段运行使用的是同一份凭据。

`[runner] kind = "container"` 是真实的 Phase runner：每个阶段在本机 Docker 上起 Harness 和 Exec container，见[架构](architecture.md#运行环境)。Exec 镜像定义取自 `profiles_dir` 下的 `images/`；issue 索引（同一个 SQLite 状态库）为每次运行提供 `search_issues`、`fetch_issue_thread` 和 Classification 提示词里的查重候选，索引里没有数据时候选为空。`state_dir` 的凭据存储要先放一份 agy 登录，见[凭据](#agy-凭据)。

`shared_group` 用于服务和 Docker daemon 分属两个用户的部署（例如 rootless Docker 跑在专用用户下）：`state_dir` 归服务用户、属组是 daemon 用户的组，权限 2770。打开后，需要读写状态目录的容器（Harness、Exec、MCP 中继和内部的辅助容器）都加入组 0，在 rootless daemon 里它对应 daemon 用户的组；两个出网代理不加入。服务进程的 umask 设为 007，运行目录建成 2770，MCP socket 所在目录改成状态目录的组、权限 0710，不再把文件改给容器用户。默认关闭：服务和 daemon 同一个用户时不需要。

`upstream_proxy` 用于主机本身只能经代理出网的部署：两个出网代理对白名单主机的 CONNECT 改为经这个 HTTP 代理再 CONNECT 一次，上游拒绝或连不上时向容器返回 502。白名单仍由容器里的代理先判定，上游代理是第二道。只接受 `http://主机:端口`。

### agy 凭据

`kibitz credentials install` 把一份 agy 登录复制进凭据存储（Docker 卷 `<prefix>-credentials`），只需一次；原文件或原卷不会被修改，之后 agy 刷新 token 写回的是这份副本：

- `--from-volume <卷名>`：从另一个 Docker 卷复制，例如登录脚本留下的卷。卷里要有 `antigravity-oauth-token` 和 `credential-user-scope` 两个文件。
- `--files <token 文件> <credential-user-scope 文件>`：从本机文件复制。

`kibitz credentials status` 只显示存储里有没有登录，以及 token 文件 SHA-256 的前 12 位，用来对比两次安装或刷新前后是否同一份；不显示内容。存储为空时退出码为 1。

重新登录后用同样的命令覆盖存储里的副本，不需要重启服务。

`[runner] kind = "fake"` 使用工作流 fake runner，按 `script` 文件的顺序回放阶段结果，格式见 `kibitzbot.testing.runner_script`。它只用于受控的测试和冒烟，内容必须是合成的。

### 没有安装 App 的公开仓库

kibitzbot 对 GitHub 的所有读取（服务核对标签和读 issue、issue 索引的回填和对账、`profile draft`、`profile validate`）走同一个入口：App 安装在这个仓库上时用该安装的 token；没有安装时，用 `[github] public_read_installation` 指定的现有安装签发的 token，只读这个仓库的公开数据。对这类仓库的写操作在发出请求之前就被拒绝。这不增加权限，也不引入新凭据；用哪个安装由运营者在配置里决定。

没有配置 `public_read_installation` 时，这类仓库一律读不了（fail closed）：`profile draft` 和 `index sync` 报错退出，`profile validate` 把它记为 rejected，服务里它的项目因标签核对失败而暂停，issue 索引的对账在日志里记一条 `ERROR`，其余仓库照常处理。没有配置文件时，接入命令只能核对 profile 格式，读不了任何仓库。

## 命令

| 命令 | 作用 |
|---|---|
| `kibitz serve` | 启动 webhook 服务（`127.0.0.1:<port>`，入口 `POST /webhook/github`）和运行队列 |
| `kibitz status` | 已加载和被拒绝的 profile 及各项目的实际写入阶段、运行中和排队的任务、已收到还没路由的投递数（`deliveries not yet routed`）、各 issue 的状态和失败原因；当场读一次额度，显示两个额度池、队列是否暂停、各类运行的预留线和能否开跑，以及心跳现在会报 up 还是 down |
| `kibitz drafts` | 每个 Draft 对应的原 issue、shadow 仓库里的编号、帖子数和最近一次评审结论 |
| `kibitz retry <owner/name>#<n>` | 为一个 issue 排一次分诊，不经过触发策略 |
| `kibitz project stage <owner/name> <stage>` | 设置项目写入阶段的运行时覆盖（急停开关），见[写入阶段](#写入阶段) |
| `kibitz profile draft <owner/name>` | 只读地收集仓库事实，写出 profile 草稿、Exec 镜像骨架和事实报告，见[接入指南](profiles.md#接入一个仓库) |
| `kibitz profile validate` | 核对 profile 目录里每个 profile 的格式，以及映射的标签在仓库里是否存在 |
| `kibitz index sync <owner/name> [--full]` | 立即对账一个仓库的 issue 索引（第一次是回填），见 [issue 索引](#issue-索引) |
| `kibitz index search <owner/name> <query>` | 按 `search_issues` 工具的方式搜索索引 |
| `kibitz index show <owner/name>#<n> [--page <k>]` | 按 `fetch_issue_thread` 工具的方式输出一个条目的一页 |
| `kibitz replay run <owner/name> <number> [<number> ...] [--again] [--candidate <目录>]` | 对已关闭、有修复 PR 的 issue 选样本，排入修复前、修复后两个 Replay 任务并运行队列，见[开发与测试](development.md#replay)；服务持有运行锁时只排队，由服务执行。`--candidate` 改用目录里还没部署的候选 profile，见[架构](architecture.md#候选-profile-的-replay-任务) |
| `kibitz replay report [<owner/name>]` | 各项目的 Replay 指标和每次运行的明细：已部署 profile 的一节用于[升档门槛](#升档门槛)；候选 profile 的结果按快照各列一节，不计入门槛 |
| `kibitz credentials install (--from-volume <卷> \| --files <token> <scope>)` | 把 agy 登录复制进凭据存储，见 [agy 凭据](#agy-凭据) |
| `kibitz credentials status` | 凭据存储里有没有登录及其指纹 |
| `kibitz webhook set-url <https URL>` | 把 App 的 webhook 指向这个地址，secret 取自 `[github] webhook_secret_file`（不显示），格式为 JSON，校验 TLS |
| `kibitz webhook deliveries [--limit <n>]` | App webhook 最近的投递：编号、时间、事件和 HTTP 状态码 |
| `kibitz webhook redeliver <投递编号>` | 请 GitHub 重新投递一次 |

`retry` 先把任务写进队列。如果没有别的进程持有运行锁（例如 `serve` 没在运行），它自己执行队列，结束时打印 issue 的状态和 Draft 位置；否则只打印任务编号，由正在运行的 `serve` 在下一次检查队列时执行。`failed` 的 issue 用 `retry` 重跑。

## issue 索引

`serve` 为每个有 profile 的仓库维护一份 issue 索引：启动时对账一次（第一次是回填全部历史），之后每 `reconcile_hours` 一次；webhook 到达时单独刷新对应的 issue。原理见[架构](architecture.md#issue-索引)。

- **回填**：也可以手动执行 `kibitz index sync <owner/name>`。输出抓取的条目数、用时和按额度类别（`core`、`graphql`）统计的请求数。每个条目大约需要一次 timeline 请求和一次 GraphQL 请求，App 看不到的 pull request 另加一次单条请求。`--full` 重新走一遍全部历史，顺带删除已删除或转走的条目。命令结束时撤销它用过的安装 token。
- **额度**：索引读取与 App 的其他用途共用 GitHub 额度。任何一个索引读取的响应报告的剩余额度（`core` 或 `graphql`）低于 `rate_floor`（默认 1000）时，该类额度重置之前索引不再发出这类请求，日志有一条 `WARNING`：webhook 触发的单条刷新推迟到重置之后（待刷新标记保留），对账和 `kibitz index sync` 等到重置再继续。分诊运行使用的 GitHub 请求不受这条下限限制，排队的运行照常开始。
- **查看**：`kibitz index search` 和 `kibitz index show` 输出与 MCP 工具相同的内容。`--before <n>` 把截断设在第 n 号 issue 的创建时间，也就是它在 Replay 里看到的样子；`--as-of <时间>` 指定任意截断时间（带时区）。

## Project profile 的核对

profile 加载时先核对格式：未知字段、缺少必填字段、取值不合法，或者两个文件声明同一个仓库，这个 profile 都不会被使用，`kibitz status` 会列出原因。第一次处理某个仓库的事件之前，还要核对 profile 映射的标签在仓库里都存在；缺少标签时项目暂停，它的事件被忽略、任务记为 `failed`，修好之后再次使用时会重新核对。部署 profile 之前用 `kibitz profile validate` 做同样的两项核对；格式说明见 [Project profile 与接入指南](profiles.md)。

## Exec 镜像的首次构建

profile 的 Exec 镜像在第一次需要时由服务构建，标签带定义内容的哈希，定义不变就不会重新构建。构建同样经主机出网代理，只能访问白名单里的主机。

基于 Debian 的 Exec 镜像（例如 `profiles/images/readboard/`，`FROM debian:trixie-slim`）构建时要用 apt 从 `deb.debian.org` 下载软件包，默认白名单里没有这个主机。第一次构建这类镜像之前：

1. 备份安装的白名单，在末尾临时加上 `deb.debian.org`（代理每个请求都重新读白名单，不需要重启）；
2. 触发这个镜像的第一次构建（例如对这个项目跑一次 Replay 冒烟），确认构建成功；
3. 把白名单恢复成备份，并用 `sha256sum` 核对与备份一致。

这一步只影响构建：Exec container 运行时经自己的出网代理只能访问镜像目录里 `egress.txt` 列出的主机，临时放行的主机不会因此对运行开放。白名单末尾的注释列出了所有只在构建时临时放行的主机，见 `deploy/host/egress-allow.txt`。

## 写入阶段

bot 对目标仓库的写操作分两级开放：

| 阶段 | 直接执行的写操作 |
|---|---|
| `shadow` | 无，全部转成 Draft |
| `publish` | 全部：👀、标签、移除标签、评论、以 duplicate 关闭、重新打开 |

- 每个项目在 profile 的 `write_stage` 里声明阶段，只能是 `shadow` 或 `publish`。写了其他值（包括旧版本的 `labels`、`comments`、`close-duplicates`）的 profile 不会加载，`kibitz profile validate` 报告拒绝，并列出合法取值。**实际阶段**是 profile 的阶段和运行时覆盖中较低的那个，永远不会高于 profile。`kibitz status` 对每个项目显示实际阶段、profile 阶段和覆盖。
- 实际阶段是 `shadow` 时，写操作不执行，转成 Draft，发到 shadow 仓库（见 [Shadow mode](#shadow-mode)）。一次运行发布到一半被降到 `shadow` 时，这次发布在降档前已经执行的写操作也列在 Draft 里，方便对照；收到事件时就加上的 👀 不在其中。
- 👀 在收到触发分诊的事件时就加上，不等运行结束；实际阶段是 `shadow` 时它出现在这次运行的 Draft 里。
- 标签只用 profile 映射过、仓库里也确实存在的标签；`needs-info` 状态按 profile 中 `needs-info` 的映射打标签。没有映射的不打；映射了但写入时仓库里已经没有的标签也不打，bot 从不新建标签。
- 以 duplicate 关闭时 `state_reason` 为 `duplicate`。bot 关闭过的 issue 被 reopen 后，bot 从头重新分诊（新的会话），并永久标记“不再关闭”：之后对它的任何关闭都被拒绝并记录下来；这次运行有 Draft 时，Draft 把它列为被拒绝的写操作。reopen 送到时如果这个 issue 还有排队中的分诊任务（例如退回队列的重跑），这个任务作废，它已完成的阶段不再复用。bot 关闭过、现在又是打开状态的 issue，即使 reopen 事件还没送到或还没处理，关闭同样被拒绝；队列每取一个任务之前都先处理已收到的事件。
- 发出关闭请求之前先在 SQLite 记下这次关闭。GitHub 明确拒绝（4xx）时清掉记录；响应丢失、结果不明时，这个 issue 按“bot 关闭过”处理，不会再关一次，之后的 reopen 同样设下“不再关闭”标记并从头重新分诊。
- 把项目调到 `publish` 之前，要先满足[升档门槛](#升档门槛)。私有的测试沙盒仓库可以在受控测试时临时调高，测完恢复成 `shadow`；生产项目不为测试上调。

### 升档门槛

升档看 bot 整体的判断质量，不按项目分别计算：单个项目的样本往往太少，算出的比率波动大。把所有项目的 Replay 结果合在一起（看不带参数的 `kibitz replay report`，它列出每个项目；每个项目只看标题带 `(deployed profile)` 的一节），满足下面四项后，运营者可以把任何已接入项目的 profile `write_stage` 调到 `publish`：

- 各项目 `<n> evaluated on both versions` 之和至少 40。`<n>` 在报告第二行 `samples: <a> selected, <b> runnable, <c> excluded; <n> evaluated on both versions`，是修复前、修复后两个版本都已跑完且都没有失败的样本数；
- 各项目 Classification 一致率（`Classification agreement (pre-fix only)`）的分子之和除以分母之和 ≥ 80%（报告的比率写成 `命中/分母 (百分比)`）；
- 各项目修复后“已修复”识别率（`post-fix "fixed" recognition`）的分子之和除以分母之和 ≥ 70%；
- 各项目修复前的重复误判（`pre-fix duplicate misjudgments`）都是 0。

门槛只算当前部署的版本跑出的结果：改了阶段提示词、Harness 设置或 agy 版本之后，用 `replay run … --again` 重跑再计算。参与计算的项目可以是只做 Replay、不启用 live 分诊的仓库（App 没有安装在上面，Replay 只读取公开内容）。候选 profile（`replay run --candidate`）跑出的结果不计入：报告把它们按快照单独列出，标题带 `not counted toward the stage gate`；同一 issue、同一提交上较新的候选结果也不会顶替已部署 profile 的结果。

- 各项的计分口径见[开发与测试](development.md#运行与报告)：一致率不计没有可映射标签的 issue，阶段失败的运行不打分，比率后面的分母就是实际计入的运行数。`reproduction confirmed` 只作参考，不是门槛。
- Replay 的运行不开放 `search_web`，live 运行开放，所以 Replay 的分数衡量的是不带搜索的配置；带搜索的 live 配置可以参考 Shadow mode 下 Draft 的评审结果，评审不是门槛。
- Draft 的评审记在运营者回复时最新的那份 Draft 帖子上（帖子和回复都按 GitHub 上的创建时间比较，同一秒内按评论编号先后；回复的 webhook 晚到、帖子在本地登记得晚也一样），`kibitz drafts` 显示的是每个 Draft 最近一份帖子上最后作出的结论；之后的运行追加新帖子时，这份 Draft 回到未评审，要重新评审。
- 达到门槛后，是否调到 `publish` 由运营者决定：把 profile 的 `write_stage` 改成 `publish`，部署后重启 `kibitz serve`（profile 在服务启动时加载），`kibitz status` 核对实际阶段。任何时候都可以用下面的急停开关退回 `shadow`。

### 急停开关

```bash
kibitz project stage <owner/name> shadow
```

运行时覆盖存在 SQLite 里，从下一次写入起生效，不需要重启 `serve`：每条写操作执行前都重新读取实际阶段，所以一次运行发布到一半时降档，已经发出的写入保留，其后的写入转进 Draft。覆盖只能设成 `shadow` 或 `publish`，其他值命令直接报错；实际阶段不会高于 profile：profile 是 `shadow`、覆盖设成 `publish`，实际阶段仍是 `shadow`。急停之后要恢复，就把覆盖设回 profile 的阶段：

```bash
kibitz project stage <owner/name> publish   # 与 profile 的 write_stage 相同
```

命令输出设置后的实际阶段，例如 `<owner/name>: write stage shadow (profile publish, override shadow)`。

从四级写入阶段的旧版本升级时，状态库打开时删除设成 `labels`、`comments` 或 `close-duplicates` 的覆盖，之后这些项目按 profile 的阶段运行；`shadow` 覆盖保留。

## 评论内容

bot 每次分诊在 issue 下只发一条评论（之后的 Follow-up 回复、重新分诊各自再发）。评论的骨架由模板生成：Classification（bug 附优先级）、复现结论与可以重跑的命令和关键输出、当前平台无法复现时所需的平台和静态检查内容、需要补充的信息、重复或已修复的指向。复现核查没通过时，评论只说明执行记录未能证实复现，不列命令，也不带 agent 写的复现摘要和复现说明；这些内容和核查结论仍留在 Draft 的 Verdict 里供运营者查看。骨架标题有中文和英文两套，其他语言用英文标题；语言取 profile 的 `reply_language`，没有时取 Verdict 的 `reply_language`。

Classification 为 `duplicate` 时，指向下面附一句固定提示。提示按这次运行的写操作计划里是否有一个不会被拒绝的关闭来选，与写入阶段无关（`shadow` 下关闭只进 Draft，提示照样按计划选）：

| 情况 | 英文 | 中文 |
|---|---|---|
| 计划关闭：指明了原 issue，关闭也不会被拒绝 | If this is not a duplicate, reply with what differs and the issue will be reopened for another look. | 如果这不是重复问题，请回复说明区别，issue 会重新打开并重新分诊。 |
| 不关闭：没有指明原 issue，或者关闭会被拒绝（issue 有“不再关闭”标记，或者 bot 关闭过、它已被重新打开） | If this is not a duplicate, reply with what differs. | 如果这不是重复问题，请回复说明区别。 |

其他语言用英文提示。

agent 撰写的文字（说明段、复现摘要、静态检查内容等）放进评论前会清洗。其中的代码原样保留：不跨行的行内代码和围栏代码块（包括写在引用块、列表里的）不清洗，GitHub 照样把它显示为代码，`Foo<B>`、`![x](…)`、`@user` 这类内容在代码里不会成为标签、图片、链接或提及；代码两边的反引号数量可能和原文不同。发出前 bot 按 GitHub 的解析方式检查两件事：每段原文里 GitHub 读出的代码正好是 bot 保留的这些代码，内容和顺序都一致（例如 bot 对围栏代码块在哪里结束的判断和 GitHub 不同，或者原文里有缩进 4 格的代码块，就不一致）；整条评论里，代码没有改变它前后文字的显示（例如文字里的链接、标签或别处定义的引用把代码的反引号读了进去，或者代码在表格里被 `|` 拆开）。任何一项不满足，各段文字就整段清洗：原文里用反引号或 `~` 写的代码当作普通文字，不再显示为代码；缩进 4 格的代码块仍显示为代码，内容和普通文字一样清洗过。修复位置、需要补充的信息这些单行显示的字段，先把换行和连续空白合并成一个空格，再按同样的方式处理，其中只有行内代码；所需平台本来就显示在代码格式里，整段清洗。代码以外的文字（整段清洗时是全部文字）按以下规则清洗：

- 去掉 HTML 注释（`<!-- … -->`，没有闭合的从 `<!--` 起到结尾全部去掉），注释也就不能把 `@` 和名字隔开；
- 去掉所有 HTML 元素的开标签和闭标签，只留标签之间的文字：元素名取 WHATWG HTML 标准的元素索引（含 `svg`、`math`），加上解析器仍会处理的废弃元素（含会被改写成 `<img>` 的 `<image>`），大小写不限。链接、图片、音视频、iframe、object、embed、表单等标签因此都不会出现在评论里，需要链接时用 Markdown 写法。不是元素名的尖括号（如 `List<Integer>`、`Vec<u8>`）原样保留，GitHub 只会把它们当作未知元素，不会显示成链接或媒体；
- 只保留对 Reporter 的 @，其他 @ 一律去掉 `@` 符号：不论前面是什么字符（`你好@user`、`a@b.com` 都算），也包括写成 HTML 实体的 `&#64;`、`&#x40;`、`&commat;`，连续的多个 `@` 一并去掉；
- 去掉 Markdown 图片：行内（链接文字里可以有成对的方括号，如 `![a [b] c](…)`；指向目标仓库的图片同样去掉）和引用式（`![alt][ref]`、`![alt][]`、`![ref]`，标签要有对应的定义行，标签里可以有转义的方括号，如 `[ref\]id]`；定义行写在引用块或列表项里（如 `> [ref]: …`、`- [ref]: …`）同样算数；连同只被图片用到的定义行及其引用块、列表标记）。前面带反斜杠的 `\![…]` 是普通的 `!` 加文字或链接，原样保留；同一段里没有定义的方括号（例如 `vec![1, 2]`）是普通文字，显示不变，但 `!` 前面会加反斜杠，因为评论里别的段落写的定义行也能把它变成图片；
- 链接按目标地址判断，与链接文字无关：只保留指向目标仓库的绝对 GitHub 地址，协议相对地址（`//host/…`）和相对路径都算仓库以外；路径里有 `.` 或 `..` 段、反斜杠或百分号编码的点和斜杠（`%2e`、`%2f`、`%5c`）的，浏览器规范化后可能出了仓库，也算仓库以外。地址按原样判断一次，再按 GitHub 的读法（解开 `&#46;` 这类 HTML 实体和反斜杠转义）判断一次，两次都在仓库内才保留。仓库以外的链接只保留文字；行内链接的括号里除地址外还有 `[` 或 `]` 的，不论地址指向哪里都只保留文字，括号里的内容一并去掉（这种写法在 Markdown 里不成链接，括号里的方括号反而会成为链接）；指向仓库以外的链接定义行（`[x]: …`，包括写在引用块或列表项里的）连同其容器标记整行去掉，地址写成 `<…>` 时只看尖括号里面；尖括号自动链接（`<scheme:…>`，任意 scheme，包括 `http:host`、`mailto:`）不在仓库内的去掉，邮件自动链接（`<a@b.c>`）一律去掉；对其他仓库的引用（`owner/name#12`）改成代码格式，不生成链接；
- 裸网址（`http://`、`https://`、`www.` 开头）按 GitHub 自动链接的范围判断：从网址开头一直到空格、制表符、换行或 `<`，中间的 `>`、不换行空格、全角空格、反引号都算在链接里。这一段在 GitHub 可能另起链接的地方分开：每个网址的开头，前面不是字母的 `https://`，跟在空白、`>`、`*`、`_`、`~`、`(` 后面的 `www.`（例如紧接在链接 `)` 后面的网址）；路径里的 `www.`（如 `docs/www.example.md`）不算。每一部分的链接按两种读法判断：一直到段尾，或者到下一部分之前结束，两种都在仓库内、且不含反引号或 `~~~`（转义会在链接里加进反斜杠）才保留，否则去掉这部分的网址。一段里分开的地方超过 8 处时，段内的网址全部去掉。GitHub 不把 `ftp://` 显示成链接，这类地址原样保留；
- 去掉一处内容可能让前后文字拼成新的链接或 @（如 `[@](…)user`），所以以上步骤反复执行，直到文字不再变化；执行 16 轮仍在变化时，去掉文字里所有的 `[`、`]`、`(`、`)`、`<`、`>`、`!`、`@`、`&` 和全部裸链接；
- 行首（含引用块、列表标记之后）可能开始 HTML 块的 `<` 前面加反斜杠，显示为普通字符：HTML 块会把评论里它后面的内容（包括模板里的命令输出）当作原始 HTML；指向目标仓库的自动链接除外；
- 反引号和连续三个以上 `~` 的第一个前面加反斜杠，显示为普通字符：文字里不会再出现用反引号或 `~` 写的代码，被截断后没闭合的代码块也就不会吞掉评论后面的内容；
- 清洗只处理每段开头 `explanation_limit` 的 4 倍长度的内容，每一步的耗时都与输入长度大致成线性；结果每段最多保留 `explanation_limit` 个字符（默认 2000），超出部分截断并以 `…` 结尾。截断不会切开 bot 保留或改成代码格式的代码：被截短的代码照样显示为代码，围栏代码块后的 `…` 另起一行。截断也不会停在网址中间或紧挨网址的地方（GitHub 会把 `…` 并进链接，半截的网址也会指向别处），这时从网址前面截断；只读开头一段时，切在网址中间的这个网址同样去掉。Verdict 的 schema 另外把每个自由文本字段（含列表里的每一项）限制在 20000 个字符以内，超出时该阶段按 `schema_invalid` 作废。

最后 bot 按 GitHub 的解析方式检查整条评论：不显示图片，链接只指向目标仓库（或评论里的脚注）。不满足时各段整段清洗；仍不满足时，各段去掉所有 `[`、`]`、`(`、`)`、`<`、`>`、`!`、`@`、`&` 和全部裸网址后再发出。这项检查不读原始 HTML，原始 HTML 由上面去掉标签的规则处理。

相关代码（`code_refs`）只显示路径加行号或符号（如 `src/paths.py:12`、`src/registry.py:lookup`），后面的其他内容一律不显示，写在代码格式里；代码格式里的换行和连续空白合并成一个空格。

### Reporter 回复后重新打开

bot 以 duplicate 关闭 issue 之后，Reporter 在这个 issue 下发新评论，bot 就把 issue 重新打开。三个条件全部满足才算：

- 事件是新评论，作者是 issue 的作者；编辑评论、其他人的评论、bot 自己的评论都不算；
- issue 当前关闭，而且是 bot 实际执行的关闭；关闭只出现在 Draft 里、之后由人手动关闭的，以及维护者关闭的，都不算。执行前 bot 再向 GitHub 核对一次关闭者：bot 的关闭请求结果不明、其实没有生效，之后由人关闭的 issue，同样不重新打开；
- issue 没有“不再关闭”标记。

已关闭 issue 上的其他事件仍然忽略。重新打开不调用 agent、不占额度，不受 Quota reserve 约束；队列整体暂停（登录失效、额度耗尽）时照样等待恢复。

实际阶段为 `publish` 时直接重新打开，之后的处理和维护者重新打开 bot 关闭的 issue 相同（见[写入阶段](#写入阶段)）：永久标记“不再关闭”，从头重新分诊一次。重新分诊的 Classification 除了正文，还读上一次判为哪个 issue 的重复，以及 issue 下 bot 账号以外的评论；评论放不下时，Reporter 这条回复总是排在第一个（见[架构](architecture.md)）。重新打开本身不发评论；重新分诊照常发结论评论，再次判为 duplicate 时不关闭，状态记为 `reported`，提示用不关闭的那种。因为有了“不再关闭”标记，同一个 issue 最多重新打开一次。

实际阶段为 `shadow` 时（例如关闭之后用急停开关降到了 `shadow`），重新打开只出现在 Draft 里，issue 保持关闭。Draft 的评审只记录结论，回复 `可以` 也不会执行；运营者认可时自己在 GitHub 上重新打开 issue，按维护者重新打开处理。

## 写入前的秘密扫描

每次运行的写操作执行之前，先扫描这次运行的全部对外文本：评论、Draft，以及各阶段的 Verdict。有写操作要直接执行时，还要扫描发布途中降档会转成的那份 Draft（含原 issue 标题），所以降档后才发出的 Draft 也在写入之前扫描过。扫描的模式有 Google OAuth token（`ya29.`、`1//`，包括紧跟在 `key:` 之类分隔符后面的写法）、GitHub token（`ghs_`、`ghp_`、`github_pat_` 等）、PEM 私钥头和 Uptime Kuma push 地址（路径含 `/api/push/`）。

命中任何一项时，这次运行的写操作一条都不执行，Draft 也不发（收到事件时已经加上的 👀 不含文字，不在此列）；issue 记为 `failed`，失败原因只写模式名和位置。同时发出一条告警，告警原因同样只含模式名和位置，不含秘密本身；这条告警写进服务日志（`ERROR` 级别），不会让心跳变成 down（见[告警](#告警)）。处理完泄露的来源后，用 `kibitz retry` 重跑。

## Quota reserve

Harness 账号的额度分两个池：`gemini-weekly`（7 天窗口）和 `gemini-5h`（5 小时窗口），由 `agy usage --json` 读出各池的剩余比例 f 和重置时间（读取不消耗额度）。Quota reserve 是每个池里留给账号所有者本人的部分，离重置越近越小。非必要的运行只有在两个池都满足下式时才开跑：

```text
f − R × (t_reset ÷ T) ≥ c
```

- t_reset 是距该池重置的时间（已过重置时间按 0 算，最多算 T）；T 是池的窗口长度。R × (t_reset ÷ T) 就是该池此刻的**预留线**。
- R：Replay（修复前、修复后）取 0.60；第三方（既不是 Reporter 也不是 Maintainer）触发的 Follow-up 取 0.20。
- c 是这类运行预计消耗的比例，按运行类型、按池分别计算：最近 10 次实测消耗的平均值。还没有实测时用初始值：Replay 修复前 weekly 0.62pp、5h 2.49pp；修复后 0.07pp、0.29pp；第三方 Follow-up 按完整运行取 0.62pp、2.49pp。
- 例：c = 0.62pp 时，weekly 池距重置还有 7 天要求剩余约 61%，3.5 天约 31%，1 天约 9%。

新 issue、`retry`，以及 Reporter、Maintainer 触发的 Follow-up 不受 Quota reserve 约束。第三方 Follow-up 的批次在合并窗口结束时先按最新读数判一次：不满足就降级忽略（不运行、不回复、不扣作者次数，事件记为 degraded）；满足才入队，调度时照常再判一次。

**何时读额度**：每次运行前读一次（同时作为闸门的输入），运行后再读一次；另外每 `read_interval_seconds`（默认 5 分钟）定时读一次，供心跳和恢复判断使用。被闸门挡住的运行留在队列里，排在它后面、能开跑的运行照常执行；之后某次读数满足条件时，它自动开跑。

**c 的样本**：一次运行跑过至少一个阶段并正常结束（没有退回队列）时，用运行前后两次读数的差值给该运行类型的 c 加一个样本，两个池各算各的。某个池在运行期间可能重置过（运行前读到的重置时间在运行后读数之前已经到了，或者池子用过之后重置时间变了），这个池的样本就作废。池子满额时 agy 报告的重置时间跟着读取时间走，第一次用量出现后才固定下来，所以从满额开始的运行，重置时间的这种变化不算重置。

**额度耗尽**：以下任一情况都按额度耗尽处理，队列暂停，事件不丢，未完成的运行留在队列里、会话保留：

- 任何一次读数里某个池的剩余比例为 0：暂停到该池重置之后，并且有一次读数显示两个池都不为 0；
- 阶段返回 `quota_exhausted`：暂停到两个池中较早的那次重置之后；
- 阶段以 `auth_failed` 以外的其他错误结束（例如文本未知的 `harness_error`），随后立即重读的额度里某个池为 0：这次失败不终结 issue，按第一种情况处理。issue 的失败原因写成 `<阶段>: <错误> (quota exhausted: gemini-5h at 0%)`，运行记录的备注写 `treated as quota exhausted: …`，服务日志有一条 `WARNING`。

暂停期间新 issue 也只排队不运行，重置后自动按顺序继续，并续接原来的会话。额度耗尽时 agy 输出的错误文本目前未知。第一次遇到时，按上面的日志或运行记录找到时间和运行，再到这次运行的 agy 日志（每次运行单独的 `--log-file`）里查看原文；agy 日志含账号邮箱，只留在本机，摘录前先去掉邮箱、凭据和本机路径。

## Follow-up

已分诊的 issue 上有人评论、编辑评论，或者 Reporter 编辑正文时，kibitzbot 等 10 分钟没有新变化（合并窗口），再把这段时间的变化合成一次 Follow-up，续接这个 issue 的会话。规则见[架构](architecture.md#follow-up)，运营时需要知道的是：

- **限流**：非 Maintainer 每人滚动 1 小时最多 3 次（与新 issue 共用、跨仓库合计），每个 issue 滚动 24 小时最多 6 次 Follow-up 运行。超出的事件不运行、不回复，只在 SQLite 的 `follow_up_events` 表里记为 `throttled`（`note` 写明哪一项限流）。Maintainer（OWNER、MEMBER、COLLABORATOR）两项都豁免，他们的批次排在其他 Follow-up 和新 issue 之前。
- **停止**：Maintainer 明确表示“有意设计”或“不是问题”，并且能在他本批的评论里原样找到依据时，issue 改为 `wontfix` 或 `invalid` 对应的映射标签，进入 `stopped`，发一条附有原话的确认，之后不再处理。模型误判时，运营者用 `kibitz retry <owner/name>#<n>` 让它重新分诊。停止信号没通过核实时，运行记录的备注写 `stop not accepted: <原因>`。
- **标签**：改判只移除 kibitzbot 自己加过的旧分类标签，维护者加的标签不动；新旧分类映射到同一个标签时不写标签。
- **失败**：Follow-up 失败不把 issue 改成 `failed`，原分诊结果保留，原因写在 `last_error`。

## 保留期

`[runner] kind = "container"` 时，`serve` 每小时清理一次运行环境的状态目录（`[runner] state_dir` 下的会话存储 `sessions/` 和运行记录 `records/`）；`[retention]` 只设期限：

- issue 关闭 `session_days`（默认 30）天后，删除它的 agy 会话文件，并忘掉 issue 上的会话 ID；这期间被 reopen 的不删。之后再有 Follow-up 时，从头重新分诊。关闭时间来自 `issues.closed` webhook。
- 运行记录里的 agy 日志（`agy.log`，含账号邮箱）在写入 `agy_log_days`（默认 14）天后删除。
- MCP 执行记录、运行摘要和其余运行记录不随会话删除，跟着运行记录保存。

删除只在这个状态目录里进行：会话目录由仓库名和 issue 编号算出，必须落在 `sessions/` 之内；运行记录里只删名为 `agy.log` 的普通文件。会话文件属于容器用户，用运行环境自己的删除方式（一个临时的辅助容器）删除，所以服务需要能调用 Docker。fake runner 没有这些状态，不做任何清理。

## 告警

服务向 Uptime Kuma 的 push 监控推送心跳，每 `heartbeat_seconds`（默认 5 分钟）一次，进程挂掉时心跳中断，Kuma 据此判断。心跳只在以下三种情况下推送 down，并附原因；三种都不成立时推 up，与队列里有没有待处理的任务无关：

| down 的原因 | 什么时候结束 |
|---|---|
| `login expired`：读额度时 agy 提示登录（`Please sign in to view account usage`），或者阶段返回 `auth_failed` | 重新登录后，至少一个读取间隔之后的下一次读数成功 |
| `quota exhausted`：见 [Quota reserve](#quota-reserve) 的额度耗尽 | 等到重置，并且读数显示两个池都不为 0 |
| `queue backlog`：最早一个未处理的 live 事件（还没处理的 webhook，或未完成的 live 任务）已等待超过 2 小时 | 积压处理掉；被 Quota reserve 挡住的任务是有意推迟，不算积压 |

登录失效和额度耗尽都会暂停队列：已收到的事件留在库里，排队的任务不运行，恢复后自动继续，并用已有会话续跑。进入暂停时立即推送一次 down，不等下一次心跳；恢复后，下一次心跳推送 up。

重新登录：用 `kibitz credentials install` 换上有效的凭据（`[quota] reader = "host"` 时还要换 `agy_home` 里的那份），不需要重启服务。`kibitz status` 显示当前是否暂停、原因和开始时间。

Kuma push 地址是秘密：只放在 `kuma_push_url_file` 指向的文件里（权限 600），不写进配置、日志和告警。推送失败时日志只记录错误类型或 HTTP 状态码。down 的原因文字在发出前经过写前秘密扫描，命中的内容被替换成 `[redacted <模式名>]`。

## 并发与资源上限

运行队列只有一个 worker，同一时间最多一个阶段在跑，所以不需要在 kibitzbot 里再限制并发的容器数。单个容器的内存、CPU 和进程数上限由 Docker 设置。在 gVisor（`runsc`）下，容器的 cgroup 限制不一定按 runc 的方式生效，部署时把 Docker daemon 放进一个有内存、CPU 和任务数上限的 systemd slice，由它兜底：哪个容器失控，被杀的也只是这个 slice 里的进程，主机上的其他服务不受影响。部署步骤见[安装](install.md)。

## Shadow mode

Shadow mode 是实际写入阶段为 `shadow` 的项目所处的模式：bot 照常处理事件，但不往目标仓库写任何东西，每次运行计划的写操作（👀、标签、评论、以 duplicate 关闭）都转成 Draft，发到配置的 shadow 仓库。与之相对的是 `publish` 阶段的 Publish mode，写操作全部直接执行。

- 每个 issue 对应 shadow 仓库里的一个 Draft issue，标题形如 `Draft: <owner/name> issue <n>`。第一次运行的内容是 Draft issue 的正文，之后的运行在下面追加评论。新建 Draft issue 之前先在 SQLite 里记下这次尝试；如果 GitHub 已经建好、本地还没来得及记录时进程退出（或响应丢失），恢复后按标题在 shadow 仓库里找到它，把它记为这次运行的首帖，不再追加评论，也不会再建第二个。
- Draft 包括：原 issue 的引用、待执行的写操作（评论是渲染好的全文）、已执行和被拒绝的写操作、各阶段的 Verdict 和核查结论。
- 原 issue 的引用写在代码格式里，原 issue 标题、渲染好的评论和 Verdict 放在代码块里，GitHub 不会因此生成链接、@ 提及或交叉引用，原 issue 的时间线上不会出现任何痕迹。
- 失败的运行不产生 Draft。
- **评审**：运营者在 Draft issue 下回复一条只有 `可以`（通过）或 `撤回`（撤回）的评论，结论记在当时最新的那份 Draft 帖子上，`kibitz drafts` 显示最近的结论。其他账号的评论、其他内容的评论都被忽略。shadow 仓库的事件只用来收评审，不会触发分诊。
