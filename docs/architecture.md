# 架构

kibitzbot 的常驻服务（Orchestrator）接收 GitHub 事件，决定是否分诊，把运行排进一个全局队列，逐个阶段调用 Phase runner，再把结果变成 GitHub 写操作。Harness 只返回 Verdict，所有 GitHub 写入都由 Orchestrator 执行（[ADR 0002](adr/0002-orchestrator-owns-github-writes.md)）。

## 事件流

```text
GitHub ──POST /webhook/github──▶ 校验签名 ─▶ 按 delivery 去重 ─▶ 写入 SQLite ─▶ 202
                                                                    │
                       ┌────────────────────────────────────────────┘
                       ▼
                   事件路由
                   ├─ 安装事件 ─────────────▶ 记录 App 安装覆盖的仓库
                   ├─ shadow 仓库的评论 ─────▶ Draft 评审（只认运营者的“可以”“撤回”）
                   ├─ 没有 profile 的仓库 ───▶ 忽略
                   ├─ profile 未通过标签核对 ─▶ 忽略（项目暂停）
                   └─ issues / issue_comment ─▶ 触发策略 ─▶ 忽略 / 记为 skipped / 限流 / 入队 / 进入合并窗口
                                                                    │
                                     合并窗口结束 ─▶ 批次放行（再查限流、类别、闸门）─▶ 入队 Follow-up
                                                                    │
                       ┌────────────────────────────────────────────┘
                       ▼
                 全局运行队列（同一时间只跑一个运行，live 先于 Replay）
                       │
                       ▼
                 issue 工作流 ─▶ Phase runner（Classification、Reproduction、Follow-up）
                       │
                       ▼
                 计划写操作（评论已渲染）─▶ 写入链路：标签核对 ─▶ 阶段闸门 ─▶ 秘密扫描
                                                         ├─▶ 执行（目标仓库）
                                                         └─▶ Draft（shadow 仓库）
```

- **接收**：服务只监听 `127.0.0.1`，入口只有 `POST /webhook/github`。`X-Hub-Signature-256` 不对返回 401；同一个 `X-GitHub-Delivery` 第二次到达返回 200，不再处理。事件先写进 SQLite 再返回 202，所以进程在确认之后、处理之前退出，事件也不会丢，重启后照常处理。
- **路由**：读取 GitHub 失败（例如核对标签时网络不通）时，事件留在库里，下一轮再处理。有 profile 的仓库，它的每个 `issues` 和 `issue_comment` 事件（不管是否触发分诊）都把对应 issue 标记给 [issue 索引](#issue-索引)，处理完这一轮事件后重新抓取。
- **触发策略**是一个纯函数（`kibitzbot.trigger.decide`），输入是事件、issue 当前状态、作者关系、限流计数和 profile，输出是忽略、记为 skipped、开始分诊、重新打开、在时刻 T 运行 Follow-up 或限流之一。目前的规则：
  - Maintainer（作者关系为 OWNER、MEMBER 或 COLLABORATOR）开的 issue 默认不分诊，记为 `skipped`；profile 的 `triage_maintainer_issues: true` 可以改变这一点。Maintainer 在 `skipped` 的 issue 下评论并 @kibitzbot 时开始分诊。
  - pull request 和 bot 自己产生的事件一律忽略。已关闭 issue 上的事件也忽略，只有一个例外：bot 以 duplicate 实际执行关闭的 issue 上，Reporter 发的新评论排队一次重新打开（issue 有“不再关闭”标记时不算），见[写操作与 Draft](#写操作与-draft)。这一步不受限流约束，因为执行之后 issue 带上“不再关闭”标记，同一个 issue 只会发生一次。
  - 非 Maintainer 每人在滚动 1 小时内最多触发 3 次，新 issue 也计入；次数按 GitHub 登录名跨所有接入仓库合计。是否豁免看事件所在仓库里的作者关系：在某个仓库是 Maintainer，那里的触发不计数、不受限；在别的仓库不是 Maintainer，那里的触发计入同一个合计。超出时不运行、不回复，只记录。
  - bot 关闭过的 issue 被 reopen：永久标记“不再关闭”，清掉原来的会话，从头重新分诊。重新分诊的 Classification 除了正文，还读两样东西（和正文一样当作数据、不当作指令）：一行“之前判为 duplicate of #N 并关闭、之后被重新打开”的说明，提示这只是上一次的判断，要按 issue 现在的内容重新判断（#N 取关闭它的那个任务在关闭时已经完成的最近一次 duplicate Classification，同一任务关闭之后又做的分类不算；关闭请求在旧版本发出、结果不明时，无法确定是哪个任务关闭的，说明里不写编号）；以及 issue 下 bot 账号以外的评论（标明作者和与仓库的关系）。评论按时间先后排列；issue 是 bot 重新打开的时，Reporter 那条触发重新打开的回复排在最前面（以 GitHub 时间线上最近一次重新打开的操作者为准，是 App 自己才算；维护者先重新打开的不算）。其他分诊只读正文。提示词作为一个命令行参数交给 agy，参数上限 128 KiB：正文本身就放不下时截短到上限，末尾注明截短，说明和评论都不再放。评论部分最多 32 KiB，加上评论会超过参数上限时更少。放不下全部评论时，触发重新打开的回复最先保留，其后 Reporter 和 Maintainer 的评论优先、新的优先；第一条放不下的截短，其余略去，并在开头注明略去的条数。截短的评论至少留下标题和一点正文，留不下就整条略去；触发重新打开的回复和这行注明只放得下一样时，留回复。这一步不受限流约束，因为标记之后 bot 不会再关闭它，同一个 issue 只会发生一次。其他人关闭后又 reopen 的 issue 不触发分诊，之后的评论照常触发 Follow-up。
  - Follow-up 事件见下一节。
- **Follow-up 与合并窗口**：
  - 已分诊（`reported`、`needs-info`）的 issue 上，bot 以外的人发评论、编辑评论，或者 Reporter 编辑正文，都会把事件放进这个 issue 的合并窗口：窗口没开就打开，开着就把结束时间重置为 10 分钟后。只改标题的编辑不算正文编辑：照常更新 issue 索引，但不进窗口、不计次数。分诊还在排队或进行中时，事件同样进入窗口，窗口等分诊完成再放行（除了 bot 关闭后又被 reopen 的 issue，分诊只读 issue 正文）。`stopped`、`failed`、`skipped` 和 bot 没见过的 issue 不触发 Follow-up。
  - 事件到达时：非 Maintainer 作者已用完每小时 3 次的，或者这个 issue 滚动 24 小时内已经有 6 次 Follow-up 运行的，这个事件只计数，不进窗口，也不重置窗口。Maintainer 两项都豁免。每日次数按运行计：一个 Follow-up 任务在它第一次开跑时记 1 次，排队多久都不影响，还没开跑的不计。
  - 窗口结束时（`kibitzbot.trigger.plan_batch`，与扣减在同一个事务里）：每位非 Maintainer 作者按滚动 1 小时计数再查一次，每批扣 1 次，扣了就超限的作者，他在这批里的事件全部移除、只计数；每日次数用完时，非 Maintainer 的事件全部移除。所以同一作者同时在多个 issue 上开着窗口，放行的批次也不会超过他的限额。剩下的事件为空就不运行。
  - 批次类别取剩下作者里身份最高的：Maintainer > Reporter > 第三方。只有第三方批次过 Quota reserve 闸门（R = 0.20）：放行时不满足就“降级忽略”，不运行、不扣次数；满足就以 `third_party_follow_up` 入队，调度时还会再过一次闸门。Maintainer 批次的队列优先级高于其他 Follow-up（也排在新 issue 之前）。同一个 issue 已有排队中、还没得出 Follow-up Verdict 的 Follow-up 时，新批次并入它，运行类型和优先级取两者中较高的。Follow-up 正在运行，或者已经得出 Follow-up Verdict、因暂停或 GitHub 失败退回队列等着续跑时，它已经读过自己的批次：窗口等它结束，再作为新的 Follow-up 放行，所以每份 Verdict 只核对它实际读到的那一批。
- **👀**：触发策略决定开始分诊时，事件处理当场就加 👀（实际阶段允许时），不等运行结束；加失败或阶段不够时，由这次运行的写入补上或列进 Draft。
- **队列**存在 SQLite 里。同一时间只有一个运行；持有运行锁的进程才执行运行，所以 `serve` 和 `kibitz retry` 同时存在时也不会并发。live 任务排在 Replay 任务之前。每取一个任务之前，先路由已落库的事件、放行到期的合并窗口：期间到达的 live 工作排到 Replay 任务前面，任务也能看到这些事件的结果（例如 reopen 设下的“不再关闭”标记）。正在跑的运行不会被打断。
- **额度与暂停**（`kibitzbot.quota_guard.QuotaGuard`）：每个任务入队时带一个运行类型（`kibitzbot.quota.RunType`：新 issue、Reporter 或 Maintainer 的 Follow-up、第三方 Follow-up、Replay 修复前、Replay 修复后；重新打开任务不运行阶段，按新 issue 的类型入队，不受闸门约束）。取任务前先读一次额度，这次读数也是 Quota reserve 闸门（纯函数 `kibitzbot.quota.gate`）的输入：受闸门约束的任务不满足条件时留在队列里，后面的任务照常执行。运行结束后再读一次，用前后差值更新该运行类型的 c。登录失效或某个额度池为 0 时队列整体暂停，暂停状态存在 SQLite 里，条件解除后自动恢复。领取任务的事务里也会再看一次暂停状态，所以暂停只要在领取之前写入（例如心跳线程的读数），各类新任务都留在队列里，恢复后按原来的顺序领取。规则见[运维](operations.md#quota-reserve)。
- **心跳**：`serve` 另起一个线程，每 5 分钟定时读一次额度，再按暂停状态和 live 积压算出 up 或 down，推送到 Uptime Kuma（`kibitzbot.heartbeat`）。运行进行中心跳照常推送。

## issue 状态机

每个 issue 一个状态：`skipped`、`queued`、`classifying`、`reproducing`、`reported`、`needs-info`、`closed-duplicate`、`stopped`、`failed`。新 issue 的生命周期：

```text
queued ─▶ classifying ─┬─▶ closed-duplicate   Classification 判为 duplicate 且指明原 issue
                       ├─▶ reported           不需要复现
                       ├─▶ reported / failed  需要复现，但 profile 没有可执行的平台（见下）
                       └─▶ reproducing ─┬─▶ reported     reproduced / not_reproduced / platform_unavailable
                                        └─▶ needs-info   复现缺信息
任一阶段失败 ─▶ failed，或者回到 queued（auth_failed、quota_exhausted，或失败后重读额度发现某个池为 0）
clone 池 fetch 失败（任何阶段之前）─▶ failed
```

- Reproduction 续接 Classification 的会话，只在 profile 声明了可执行平台时进入。agent 判断这个 issue 只会出现在别的平台上时，结论是 `platform_unavailable`，必须写明 `required_platform` 和 `static_findings`；`needs_info` 必须列出 `missing_info`。缺这些字段的 Verdict 按 `schema_invalid` 处理（`kibitzbot.verdict.outcome_problems`）。
- **profile 没有可执行平台**（v1 只有 `linux` 可以执行）而 Classification 认为需要复现时，不进入 Reproduction：所需平台取 profile 声明的平台，静态内容取 Classification 的 `static_findings` 和 `code_refs`。只有 Phase runner 交来的静态证据核对（`audit`）为 `passed` 时才出 `platform_unavailable` 报告；否则 issue 进入 `failed`，不产生任何写操作。
- **复现核查不通过**时，Verdict 已降级为 `not_reproduced`，照常出报告：评论只说明执行记录未能证实复现，不列命令，也不带 agent 的复现摘要和复现说明；核查结论记录在运行记录里，Draft 里的 Verdict 照常显示。核查规则见[复现核查](#复现核查)。
- **阶段失败**只看 `PhaseOutcome.error_kind`。失败的运行不产生任何写操作或 Draft：
  - `auth_failed`、`quota_exhausted`：事件不终结，运行回到队列，issue 回到 `queued`，会话保留，下次从未完成的阶段继续；同时队列暂停，直到重新登录或额度重置；
  - 其他错误（超时、Soft denial、schema 不符、运行环境错误等）：先立即重读一次额度。某个池为 0（或读额度时提示登录）时按上一条处理，因为额度耗尽时 agy 的错误文本未知，判断不依赖文本；否则 issue 进入 `failed`，失败原因记录下来，可以用 `kibitz retry` 重跑。判定点是 `kibitzbot.workflow.failure_disposition`。
  - Verdict 即使没有报错，也要再按该阶段的 schema 校验一次，不符时按 `schema_invalid` 处理。
- 运行开始时 issue 已经关闭的，不再分诊，记为 `skipped`。
- 标记了“不再关闭”的 issue 再被判为 duplicate 时，关闭被拒绝，状态记为 `reported`。
- `closed-duplicate` 的 issue 被重新打开（维护者重新打开，或 Reporter 回复后 bot 重新打开）时回到 `queued`，从头重新分诊。
- 写入前的秘密扫描命中时，这次运行的写操作一条都不执行，issue 进入 `failed`。
- `stopped` 状态属于 Follow-up（Maintainer 表示“有意设计”或“不是问题”），之后这个 issue 不再推进，运营者可以用 `kibitz retry` 让它重新分诊。

### Follow-up

Follow-up 运行续接 issue 的会话（`--conversation`），提示词里是这一批的变化：每条评论带评论 ID、作者和作者关系，同一条评论在批内多次编辑只给最新内容。整段提示词会超过 128 KiB 的命令行参数上限时，这一批只用模板其余部分留下的空间，按重新分诊评论的规则取舍：Reporter 和 Maintainer 的变化优先、新的优先，第一条放不下的截短，其余略去并在开头注明条数。Follow-up Verdict 的各字段可以组合：

1. **停止信号**必须能核实，三个条件都满足才算：`maintainer_stop` 不是 `none`；`stop_source_comment_id` 指向本批里一条作者关系为 OWNER、MEMBER 或 COLLABORATOR 的评论；`stop_quote` 不为空并原样出现在这条评论里。核实通过时忽略其他字段：“有意设计”改为 `wontfix`、“不是问题”改为 `invalid`，按 profile 映射重新打标签（没有映射就不打），issue 进入 `stopped`，只发一条确认，确认里引用这段原话，方便 Maintainer 纠正误判。核实不通过时当作没有停止信号，原因记在这次运行记录的备注里。引文核对只能证明理由出自 Maintainer 的原话，这段话是否真的要求停止仍是模型的判断。
2. 否则依次执行：`classification_change`（重新打标签）、`rerun_reproduction`（续接会话跑 Reproduction，照常核查；profile 没有可执行平台时忽略并记录）、`reply_needed`（发回复）。重跑了 Reproduction 时总会发评论报告结果，issue 按结果进入 `reported` 或 `needs-info`；没有重跑时状态不变。
3. `recorded_context`（平台、版本等）追加到 issue 的状态里。

- **改判与标签**：新旧 Classification 按 profile 映射成标签后比较，映射到同一个标签（例如 `proposal` 和 `enhancement` 都映射到 `enhancement`）时不产生任何标签写操作。不同时，只移除 bot 自己按映射打上的旧分类标签：写入链路按写入记录核对，只有 bot 执行过添加、且之后没有移除过的标签才会被移除；执行添加时只把 issue 当时还没有的标签记为 bot 加的，issue 上已经有的同名标签（例如维护者先加的）不算；这份归属在发出添加请求之前就记下，GitHub 已执行、但回包丢失而重试时仍算 bot 加的；只在 Draft 里出现过的添加，移除也只出现在 Draft 里。`label_map` 以外的标签、维护者自己加的标签都不动。移除标签是一种写操作（`unlabel`），和其他写操作一样在 `publish` 阶段执行、在 `shadow` 阶段转成 Draft，经过同一个阶段闸门和秘密扫描。
- **语言**：回复跟随最近一条人发评论（bot 账号的评论除外）的语言，profile 的 `reply_language` 可以强制指定，这时各阶段的提示词也要求 agent 用这个语言写说明段。kibitzbot 按文字所属的书写系统判断（汉字、假名、谚文、西里尔字母），拉丁字母的语言都按英文骨架处理。
- **失败**：Follow-up 的阶段失败或写入被秘密扫描拦下时，不产生任何写操作，issue 保持原来的状态，失败原因记在 `last_error`；之后的评论照常触发 Follow-up。`auth_failed`、`quota_exhausted` 时运行回到队列，规则与分诊相同。
- **会话已删除**：issue 的会话文件过了保留期被删除后（见[清理与持久数据](#清理与持久数据)），再触发的 Follow-up 改为从头重新分诊。

### 崩溃恢复

每个阶段的 Verdict 一完成就写进运行记录，会话 ID 存在 issue 上。服务重启后，上次没跑完的运行回到队列，从第一个还没有 Verdict 的阶段继续，并续接原来的会话。

## clone 池

live 运行的代码来自 clone 池（`kibitzbot.clone_pool.ClonePool`）：每个接入仓库在 Orchestrator 的状态目录下有一个 bare clone，按 `<owner>/<name>` 存放（配置项 `clone_pool`）。live 任务第一次运行时，Orchestrator 经 GitHub API 取默认分支名，把这个分支 fetch 进 clone（不存在时先完整 clone 一份，建好后才放到位），任务固定在 fetch 到的那个提交上，clone 和提交随任务记进 SQLite；Phase runner 再从这个 clone 建每次运行的 worktree。这样运行用的提交一定在 source 里。任务退回队列或重启后续跑时不再 fetch，沿用原来的提交，已完成阶段的 Verdict 和续跑的阶段因此看的是同一份代码；原提交已不在 clone 里时按 fetch 失败处理。由还不固定提交的旧版本开始、已有完成阶段却没有固定提交的任务，续跑时从头开始：已完成的阶段作废，会话清掉，重新 fetch 后在新会话里从第一个阶段跑起。fetch 失败时不进入任何阶段：issue 进入 `failed`，原因以 `clone pool:` 开头，修好后用 `kibitz retry` 重跑。读取 GitHub API 失败时与其他 API 失败一样，任务回到队列。

fetch 的远端由配置项 `clone_remote` 决定，默认 `https://github.com/{repo}.git`；测试和本机端到端运行把它指向本地的 bare repo。App 安装覆盖的仓库用安装 token 认证：token 只通过这一次 git 进程的环境变量（`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` 设置 `http.extraHeader`）交给 git，不写进 clone 的配置、remote URL、命令行参数或日志；App 未安装的公开仓库不带凭据读取。git 不读宿主的全局和系统配置。clone 池本身不挂进任何容器，容器只拿到从它 clone 出来、不带 remote 的 worktree，所以 token 和远端地址都不会进入运行环境。

## 运行环境

真实的 Phase runner（`kibitzbot.runtime.phase_runner.ContainerPhaseRunner`）每个阶段从零搭一次运行环境，按 [ADR 0003](adr/0003-isolate-runs-from-shared-host.md) 和 [ADR 0006](adr/0006-run-commands-in-credential-free-exec-container.md) 把持有凭据的 Harness 和执行命令的环境分开：

1. 从 `RunContext.source` 建出本次的 worktree：一个自包含的 clone（独立对象库，不配置 remote），以分离 HEAD 检出 `RunContext.commit`。git 不读宿主的全局和系统配置，宿主上配置的过滤器和 hook 不作用于仓库内容。live 运行的 source 是 clone 池里的仓库；Replay 的 source 是调用方准备的受限 clone（只含该提交及其祖先，没有 remote）。
2. 启动下面的容器和网络，Orchestrator 里起本次运行的 MCP 服务。
3. 经 `AgyHarness` 跑一个 `agy -p` 进程，做该阶段的证据核查，写运行记录。Replay 的 Reproduction 在这些容器关闭后，还要在新的 worktree 和新的 Exec container 里重跑声称的命令（见[复现核查](#复现核查)）。
4. 不论成败，删除容器、网络、worktree（包括重跑用的）、HOME 和构建产物。

```text
Harness 网络（internal）                        Exec 网络（internal）
  agy     Harness container                       exec    Exec container（worktree、共享缓存）
  mcp     转发到 Orchestrator MCP socket 的中继      xproxy  出网代理：Exec 镜像声明的包仓库
          （别名 kibitz-mcp）                              （别名 egress-proxy）
  hproxy  出网代理：agy 的 API 主机
          （别名 egress-proxy）
```

所有容器以 uid 10001 运行，根文件系统只读，丢弃全部 capability，设置 `no-new-privileges`，并限制内存、CPU 和进程数；哪个容器都拿不到 Docker socket。OCI 运行时可配置（`RuntimeConfig.container_runtime`，例如部署主机上的 `runsc`），本机开发可以用默认的 runc。容器之间用别名（`egress-proxy`、`kibitz-mcp`）找到代理和 MCP 中继，别名由 Orchestrator 在启动代理和中继后以 `--add-host` 写进客户容器的 `/etc/hosts`，不依赖 Docker 的内嵌 DNS：在 rootless daemon 上的 gVisor 沙箱里，那个解析器连不上。只有两个代理同时接在默认 bridge 上，它们只放行 HTTPS CONNECT 到白名单主机，不解密、不转发明文 HTTP，每个请求的主机名和结论记进运行记录。

**服务和 Docker daemon 分属两个用户**（`[runner] shared_group = true`，部署主机上的形态）：daemon 是 rootless Docker，跑在专用的运行用户下，其中容器的 uid 10001 映射到这个用户的子 uid，碰不到服务用户的文件。状态目录归服务用户、属组是运行用户的组（setgid，2770），服务进程 umask 007。需要读写状态目录的容器（Harness、Exec、MCP 中继、内部辅助容器）额外加入组 0，它在 rootless daemon 里对应运行用户的组，所以容器经组权限读写挂进来的目录，不需要把文件改给容器用户；两个出网代理不挂任何主机目录，也不加入。每个容器能看到的仍只是挂进去的那几个目录：Exec 只有 worktree 和共享缓存，凭据存储只挂进 Harness。

**两级出网代理**（`[runner] upstream_proxy`）：主机对 rootless daemon 的出网另有一层防火墙和代理时，容器里的代理先按本次运行的白名单判定，放行的 CONNECT 再经主机代理连目标；主机代理有自己的白名单（所有运行用到的主机的并集），容器绕开第一层也出不去。上游拒绝或不可达时，容器看到 502。

### Harness container

- **镜像**（`src/kibitzbot/runtime/images/harness/`）：未修改的 agy，版本、各架构的版本化下载地址和 SHA-512 都写死在镜像定义里，构建时校验；安装目录归 root 所有、权限 0555，再设 `AGY_CLI_DISABLE_AUTO_UPDATE=true`（agy 只认这个字符串），所以自动更新和 `agy update` 都改不了二进制。
- **HOME**：每次运行新建，只放生成的三份文件：`settings.json`、`~/.gemini/config/mcp_config.json` 和本次运行的主 agent 定义。不带入共享的 `~/.gemini/config/config.json`，传给 agy 的环境变量里没有任何秘密。
- **凭据**：持久的凭据存储里只有 agy 的 token 文件和 user-scope 文件，以单文件方式可写挂进 HOME。agy 刷新 token 后原地写回，刷新结果因此直接留在存储里；Orchestrator 只比较前后的指纹，不读内容。
- **会话**：每个 issue 在会话存储里有自己的 `conversations/` 和 `brain/`，挂到 HOME 的对应位置，后续阶段和 Follow-up 用 `--conversation` 续接。
- **出网**：只经代理到 `daily-cloudcode-pa.googleapis.com`、`oauth2.googleapis.com`、`www.googleapis.com`；没有外部 DNS。`NO_PROXY` 含 MCP 中继的名字，MCP 请求不经代理。
- **生成的 settings**：固定 default 模式和 `toolPermission: request-review`；deny `command(*)`、`read_url(*)`、`execute_url(*)`、`download_url(*)` 以及读取 `~/.gemini`、`~/.config/antigravity`（读的 deny 同时禁止写）；allow 工作区 `/work` 的读写和 `mcp(kibitz/*)`。agy 启动时会改写这个文件，所以每次运行重新生成。
- **工具集**：每次运行生成一个自定义主 agent（`--agent`），它的工具白名单就是 Harness 的全部内置工具：`finish`、`read_file`、`write_file`、`edit_file`，live 运行另加 `search_web`；MCP 工具经 `inheritMcp` 继承。内置的命令执行、子代理、网页抓取都不在工具集里，上面的 deny 规则是第二层。agent 名称每次不同。决策见 [ADR 0007](adr/0007-whitelist-harness-tool-set.md)。
- 目标仓库只有根目录的 `AGENTS.md`、`GEMINI.md` 原样保留（agy 会自动读取），提示词声明 bot 的指令优先；Project profile 的说明只放进提示词，不写进 checkout。
- **工作区定制**：agy 会从工作区根目录的 `.agents/`、`.agent/`、`_agents/`、`_agent/` 加载 rules、skills、agents、hooks、MCP server 和 plugins，并自己执行其中的 hooks 和 stdio MCP server。这四个目录在 Harness 和 Exec 两个容器里都挂成只读的空 tmpfs，仓库里带的、运行中写的都到不了 agy。宿主在起容器之前，先把这四个路径整理成空的真实目录：符号链接、文件和带内容的目录一律删除，不跟随链接，也不读取内容。挂载目标因此不会是符号链接，tmpfs 不会被带到容器里别的路径上。决策见 [ADR 0008](adr/0008-hide-workspace-customizations-from-agy.md)。

### Exec container 与 MCP 执行工具

- **镜像**：profile 的 `exec_image` 指向 `profiles/images/` 下的一个目录时，从该目录构建（标签带定义内容的哈希），目录里的 `egress.txt` 列出 Exec container 可以经代理访问的主机；否则把它当作镜像引用直接使用，不开放任何出网。第一个镜像是 `profiles/images/lizzieyzy-next/`（Java 21、Maven、Xvfb、CJK 字体，可多架构构建），Maven 经 `egress-proxy:3128` 解析依赖，本地仓库放在共享缓存里。镜像需要提供 `bash` 和 coreutils 的 `timeout`，uid 10001 的 HOME 要可写（运行时设为 `/tmp`）。
- **挂载**：同一份 worktree 挂在 `/work`，该镜像的共享缓存挂在 `/cache`，`/tmp` 是可执行的 tmpfs；四个工作区定制目录和 Harness 一样是只读的空挂载点（见上），容器里删不掉、改不了名、写不进。没有凭据、没有 Harness 的 HOME。`shared_group` 布局下 worktree 的属主不是容器用户，git 默认拒绝读这样的仓库，所以容器的环境变量（`GIT_CONFIG_*`）把 `/work` 设为 git 的 `safe.directory`，命令可以直接读 checkout 的提交历史。
- **MCP 服务**在 Orchestrator 进程里运行，监听本次运行专用的 Unix socket（放在固定的 `/tmp` 下一个只有 Orchestrator 用户可进入的目录里，`shared_group` 时改为状态目录的组、权限 0710，只有中继容器经组进入；只把放 socket 的那一层挂进中继容器；运行结束即删除。父目录固定且很短，不随状态目录或 `TMPDIR` 变化，所以两者再长，socket 地址也不会超过 `AF_UNIX` 的长度上限；万一完整路径超限，启动 MCP 服务时就明确报错）；运行记录仍写在状态目录里。Harness 网络上的中继容器把 `kibitz-mcp:8080` 转发到这个 socket。服务只接受 `/mcp/<run id>` 路径和本次运行随机生成的 bearer token，token 只写在 HOME 的 `mcp_config.json` 里，那里在读取 deny 的范围内。服务按 HTTP/1.0 每个连接处理一个请求：实测 agy 在长连接上完成 `initialize` 之后就不再继续握手，工具也就不会出现。
- **工具可用性**：agy 在 MCP 握手失败时不报错，带着“缺工具”继续运行。所以以服务端日志为准：本次运行的 run id 下出现过 `initialize`，才算执行工具可用，否则该阶段按 `harness_error` 失败。
- **`exec_command`** 用 `docker exec` 在 Exec container 里以 uid 10001 运行 `bash -c <命令>`，工作目录限定在 checkout 内。每条命令有超时（默认 300 秒，agent 可以要求更短或更长，上限 1800 秒）。执行记录里 stdout 和 stderr 各保留 16000 字节，超出时保留开头和结尾，中间注明省略的字节数。
- **返回给 agent 的输出有上限，执行记录完整保存**：MCP 服务对每个工具返回给 agent 的结果统一设上限，按 UTF-8 计 4000 字节；超出时只返回开头和结尾，中间注明省略的字节数，`structuredContent` 放不下时不返回。返回的内容从工具自己保存的文本（对 `exec_command` 就是执行记录里的那份）截取，agent 看到的每一行都在执行记录里，复现核查因此不受影响。原因：agy 1.5.23 会把过长的工具结果换成预览，再让 agent 去读 agy HOME 里的完整输出文件，而 settings 禁止读那个目录，这次读取会让整个阶段按 Soft denial 作废。实测约 6.6 KB 的结果原样到达、约 16 KB 的被换成预览；agy 按字符、字节还是 token 计数未确认，4000 字节在多字节文字下也留有余量。
- **执行记录**：每条命令写一条 `{command, cwd, exit_code, timed_out, stdout, stderr, duration, started_at}`，超时的命令 `exit_code` 为空。记录由 Orchestrator 写，不在 Exec container 里，命令改不了它；它是复现核查的权威依据。
- **issue 索引查询工具**：同一个 MCP 服务还提供只读的 `search_issues` 和 `fetch_issue_thread`（`DockerBackend(run_tools=...)` 按运行注入），数据只来自本地索引，工具不持有 GitHub 凭据。它们自己分页，每次返回连同 `structuredContent` 都在上述 4000 字节以内，不靠服务的截断，见 [issue 索引](#issue-索引)。

### 阶段失败与证据核查

- 建 worktree、构建镜像、启动容器或 MCP 服务失败，记为 `runtime_error`；关闭运行环境或删除运行目录失败（例如 Docker 中途不可用）也不会让 runner 抛出异常：失败写进运行摘要（`run.json` 的 `cleanup_errors`，删不掉的运行目录记在 `left_behind`，留待以后清理），阶段本来没有失败时记为 `runtime_error`，服务继续处理下一个任务；agy 自身的失败照 `PhaseResult.error_kind`；MCP 执行工具不可用记为 `harness_error`。
- Soft denial 判定在四条依据之外还有两条：任何运行出现子代理步骤（`step_type=subagent`），或者 Replay 运行出现 `search_web` 步骤，该阶段都按 `soft_denied` 作废。第 4 条“命令类步骤 `DONE` 但没有 output”同样适用于 MCP 执行工具（`mcp_<server>_exec_command`）。live 运行的 `search_web` 查询记进运行记录。
- **静态证据核查**：profile 没有可执行的平台、Classification 又认为需要复现时，runner 在删除 worktree 之前核对：`static_findings` 不为空、`code_refs` 至少一条；每条 `code_refs` 指向 worktree 里存在的文件；这些文件在本阶段被 Harness 的 `read_file` 成功读过，或者被执行记录里某条能显示文件内容的命令读过（如 `cat`、`sed -n`、`head`、`grep`、`git show`）。执行记录只有成功（退出码 0、没有超时）且有标准输出时才算数。命令按管道和命令列表拆开逐段判断；只列举或查看元数据的命令（`ls`、`find`、`stat`、`test`、`file`、`wc` 等，清单见 `kibitzbot.runtime.audit.LISTING_COMMANDS`）提到这个文件不算读过。`git` 只认能输出内容的形式：`show`、`blame`、`cat-file -p`；`grep` 不能只要文件名或计数（`-l`、`-L`、`-c`、`-q` 等）；`log` 要带 `-p`／`--patch`／`-L`，`diff` 不能只要文件名或统计（`--name-only`、`--name-status`、`--stat`、`--numstat`、`--shortstat`、`-s` 等）。git 选项按 git 的规则解析：组合短选项逐个计（`-il` 即 `-i -l`），带参数的选项（如 `-A3`、`-e <模式>`、`-m 1`）吃掉词内余下的字符或下一个词，参数不当作选项。`git log -- <文件>`、`git diff --name-only`、`git grep -il` 这类只查名称、计数或历史的命令不算读过。结论写进 `PhaseOutcome.audit`。

### 复现核查

Reproduction 的结论只有经过执行证据核对才算数。Verdict 列出的命令不论结论是什么都要核对；`platform_unavailable` 和 `needs_info` 不列命令时不依赖命令，不做这项核对。

1. **对照执行记录**（live 和 Replay 都做）：Verdict 里的每条命令，都要在本阶段的 MCP 执行记录里找到命令字符串相同的一条，退出码相同，`output_excerpt` 的每个非空行都出现在那条记录的 stdout 或 stderr 里。同一条命令跑过多次时，有一次符合即可。`reproduced` 还要求至少列出一条命令、至少有一行摘录：只看退出码分不清环境错误和目标断言失败（例如 X11 报错和断言失败都是 exit 1）。没有执行记录就不可能得出 `reproduced`。
2. **重跑**（只在 Replay 的 `reproduced` 结论上做，第一步通过之后）：本次运行的容器关闭后，把 agent 对 worktree 的改动（新建的测试、小程序等，`.gitignore` 忽略的构建产物和四个工作区定制目录不算）取成补丁，存进运行记录（`workspace.patch`）；再从同一个 `RunContext.source` 新建一个干净的 worktree，检出同一个提交，应用补丁，新开一个 Exec container（没有 Harness），按 Verdict 列出的顺序、在执行记录里的工作目录下重跑这些命令，超时取执行工具的上限。每条命令的退出码和摘录行都要和声称的一致。重跑结果写进运行记录（`rerun.jsonl`）。补丁只用于这次重跑，不推送，也不提交到目标仓库。

   容器关闭后，worktree 连同其中的 `.git` 都只当作数据：取补丁时，git 用的是在本次运行目录（状态卷上）里临时新建的私有仓库（自己的配置、索引和新对象，借用 `RunContext.source` 的对象），以 worktree 作工作区，并以本次运行的提交为基准，不使用服务的 `/tmp`。容器写进 `.git` 的过滤器驱动、fsmonitor hook 和其他配置都不会生效，worktree 里的属性文件在没有配置驱动时也不执行任何命令。git 存入任何内容之前，先只用 `lstat` 统计新增和改动的文件：未被忽略的新文件（边由 git 列出边统计），以及类型或大小与该提交不同的已跟踪文件。超过 10000 个文件或 32 MiB 时立即停止统计并结束列出文件的 git 进程，不取补丁，重跑判为失败，原因写进 `audit_problems`。agent 自己写的测试和小程序只有几 KB，构建产物通常已被忽略，这个上限让补丁在内存里和运行记录里都远小于服务的内存上限。应用补丁用的是宿主新建的干净 worktree，`git apply` 拒绝写进 `.git`、写到 worktree 之外或经符号链接写出去的路径。宿主读 Harness 日志目录时不跟随符号链接，也不读非普通文件。

任一步不通过（包括重跑本身没能启动），`audit` 为 `failed`，Verdict 的 `outcome` 降级为 `not_reproduced`，`error_kind` 保持为空：这不算阶段失败。不通过的原因和降级记在运行摘要（`run.json` 的 `audit_problems`、`downgraded`）里。唯一的例外是候选 profile 的任务在重跑时发现镜像定义已不是排队时记录的那份：这时该阶段按 `runtime_error` 失败，见[候选 profile 的 Replay 任务](#候选-profile-的-replay-任务)。

### 清理与持久数据

- 每次运行结束删除 worktree、HOME、agy 日志目录和构建产物；运行记录（agy 的 stdout、stderr 和日志，MCP 日志，执行记录，运行摘要，Replay 重跑时还有 agent 的工作区补丁和重跑记录）另存，agy 日志含账号邮箱，只留本地。
- **保留期**（`kibitzbot.retention`，`serve` 每小时检查一次，期限可配置，见[运维](operations.md#保留期)）：issue 关闭 30 天后删除它在会话存储里的目录（`live/<owner>/<name>/<number>`），并忘掉 issue 上的会话 ID；关闭后又 reopen 的不删。运行记录里的 agy 日志保留 14 天。MCP 执行记录和运行摘要跟着运行记录走，不随会话删除。删除只发生在配置的状态目录里：会话目录由仓库名和编号算出，必须落在会话存储之内；运行记录里只删名为 `agy.log` 的文件，符号链接不跟随。
- 共享缓存每个 Exec 镜像一个目录，总量超过上限（默认 20 GiB）时按最近使用时间从旧到新删除，正在用的不删。
- 镜像按周期清理（默认每天一次）：只清理本实例的镜像。镜像名带实例的前缀（`RuntimeConfig.prefix`，默认 `kibitz`，例如 `kibitz-harness:<哈希>`），并带有记录前缀的标签；其中标签不是当前定义的（旧版本）和悬空的层被删除。排队中和运行中的候选 Replay 任务所用的候选镜像不算旧版本，照样保留（见[候选 profile 的 Replay 任务](#候选-profile-的-replay-任务)）。共用一个 Docker daemon 的实例要用不同的前缀，彼此的镜像互不覆盖、互不清理。

## 候选 profile 的 Replay 任务

`kibitz replay run <owner/name> <number> … --candidate <目录>` 用一份还没部署的 profile（候选 profile）排 Replay 任务，任务由服务在实时任务之间执行，不用停服务。全程只有服务的一个状态库和一把运行锁。

- **读取与校验**：目录的布局和 `profiles_dir` 相同，即 profile YAML 加 `images/<名字>/` 镜像定义。命令从中找到目标仓库的 profile，按服务加载 profile 的规则校验格式，再核对仓库的标签（`kibitzbot.replay.candidate`、`Orchestrator.load_candidate`）。服务已加载的同名 profile 不参与；目标仓库也可以是服务没有 profile 的仓库。
- **信任边界**（[ADR 0005](adr/0005-project-profiles-live-in-kibitzbot.md)）：候选目录本身、到 profile 文件为止的每一级目录和 profile 文件，以及 `images/`、profile 用到的镜像定义目录和其中的全部文件与子目录，都必须属于 root，组和其他人没有写权限，也不能是符号链接。不满足时命令拒绝排队，并指出是哪个路径。
- **排队**：任务写进服务的状态库。每个任务记下候选标记、profile 文件内容的快照和它的 SHA-256、候选目录的位置，以及所用镜像定义的内容摘要（profile 直接写镜像名时没有这一项）。命令照常尝试拿运行锁，服务持锁时只排队，并提示由服务执行。
- **身份**：profile 摘要和镜像定义摘要一起构成候选的身份，Replay 的样本选择、任务和结果都按身份分开（`ReplaySample.candidate`、`CandidateSnapshot.key`）。候选与已部署 profile 互不复用、互不顶替，同一 issue、同一提交也是如此；候选重新选样或排除样本，不改变已部署 profile 的样本、排队任务和计分。同一身份内照旧是“失败的重试，成功的跳过，除非 `--again`”；改了 profile 或镜像定义就是新身份，再跑时直接排队。
- **执行**：服务按原来的通道顺序取任务，live 先于 Replay，一次一个，正在跑的任务不会被打断；候选任务和其他 Replay 任务一样受 Quota reserve 约束。执行时用快照里的 profile，不查服务加载的 profile。Exec container 的镜像定义从候选目录的 `images/` 读取（`RunContext.exec_images`），首次运行和复现核查的重跑都是如此；直接写镜像名的 profile 照旧把它当作镜像引用。每个阶段开始前重新核对镜像定义：已删除、读不了、内容与记录的摘要不同，或者不再满足上面的所有权要求时，任务以对应的原因失败（`failed: <阶段>: candidate Exec image definition …`），不使用改动后的定义。构建镜像时，运行环境先把定义复制到一个私有的临时目录，副本的摘要与记录一致才从副本构建，所以核对之后才改动的定义也不会被构建；不一致时该阶段失败，任务同样以上面的原因结束。复现核查的重跑遇到这种情况也按阶段失败处理，不算核查不通过。
- **计分**：升档门槛只用已部署 profile 的样本和结果。`replay report` 在已部署 profile 的一节之后，按候选（profile 摘要和镜像定义摘要）各列一节，用快照里的 profile 计分，给出候选自己的样本数和各项指标（`kibitzbot.replay.report.score_candidate`）；仓库还没有已部署 profile 时也照样列出。同一 issue、同一提交上较新的候选结果不会顶替已部署 profile 的结果。

## issue 索引

每个接入的仓库在状态库里有一份 issue 和 pull request 的本地索引（`kibitzbot.index`）。它给 Classification 提示词提供查重候选，也是 MCP 查询工具的数据来源。索引能还原任何一个条目在某个截断时间点的样子，Replay 用它对 agent 隐去截断之后才发生的事。

### 存什么、从哪里来

每个条目存一份抓取时的当前值，加上倒推所需的历史。读取只用 App 已有的 Issues（读）和 Metadata 权限：

| 内容 | 来源 |
|---|---|
| 标题、正文、状态、关闭原因、作者、创建和更新时间、当前标签 | REST `GET /repos/{repo}/issues/{n}`（或 issues 列表里的同一条） |
| 是否 pull request、合并时间 | 同上的 `pull_request` 字段及其 `merged_at` |
| 评论 | REST timeline 的 `commented` 事件 |
| 标签变化、改名（旧标题和新标题）、关闭和重开 | REST timeline 的 `labeled` / `unlabeled`、`renamed`、`closed` / `reopened` |
| 提到该条目的 pull request（及其合并、关闭时间） | REST timeline 的 `cross-referenced` |
| 引用该条目的提交、关闭它的提交 | REST timeline 的 `referenced`、`closed` 的 `commit_id` |
| pull request 的合并提交 | 该 pull request 自己的 timeline 里 `merged` 事件的 `commit_id` |
| 关闭原因（每一次关闭）、关闭者（pull request 或提交） | GraphQL `ClosedEvent.stateReason`、`closer` |
| 侧栏关联的 pull request | GraphQL `ConnectedEvent` / `DisconnectedEvent` |
| 正文和评论的编辑历史 | GraphQL `lastEditedAt` 和 `userContentEdits`（每个版本的全文，最早一条就是原文） |

没有 Pull requests 权限时，issues 列表里不出现 pull request，所以对账时按编号逐个抓列表跳过的编号。

GraphQL 的评论、关闭和关联事件、编辑历史每页最多 100 条，索引逐页读到最后一页。编辑历史读不全时，这段文字按“没有编辑历史”处理；关闭和关联事件读不全时，或者条目的第一个 GraphQL 查询报告了错误、又没有返回关闭和关联事件时（GitHub 字段出错时会把最近的可空父字段置为 null，于是数据可能整体为空，也可能只有仓库、条目或 timeline 为 null），这次抓取失败、条目不写入，已存的记录保持原样，留待下一次刷新或对账，不会存一份少了关闭原因或关联的记录。GraphQL 正常应答、只是没有这个条目的数据时，文字仍按“没有编辑历史”处理。

### 保持最新

- **webhook**：有 profile 的仓库，`issues` 和 `issue_comment` 事件把对应条目标记为待刷新，`Orchestrator.step` 在处理事件之后、执行队列之前重新抓取。某个条目抓取失败时只保留它自己的标记，下一轮再试，其余条目照常刷新。索引的 GitHub 额度低于 `[index] rate_floor` 时，这一轮刷新整体推迟（标记保留），不等额度重置，也不再发出这类请求（包括查询仓库安装关系的请求），队列里的运行照常开始。
- **对账**：`serve` 启动时和之后每隔 `[index] reconcile_hours`（默认 6 小时）对每个仓库对账一次。某个仓库第一次对账时回填全部历史（列出全部 issue，再补上列表里缺的编号）；之后只重抓上次对账开始前 10 分钟以来更新过的 issue、仍然打开的 pull request，以及新出现的编号。列表里最大编号之后的编号（列表看不到的 pull request）逐个探测，直到遇到确认不存在的编号；某个编号抓取失败时把它标记为待刷新、继续往后探测，连续失败 5 次（例如网络中断）时停止，剩下的编号留给下一次对账。`kibitz index sync <owner/name> --full` 重新走一遍全部历史，顺带删掉已经删除或转走的条目。单个条目抓取失败时，对账记一条 `WARNING`、把它标记为待刷新，然后继续处理其他条目。对账在自己的线程（或命令行）里运行，额度低于 `rate_floor` 时在原地等到重置再继续，不影响处理队列的线程。
- 每个条目整体替换，查询不会看到更新到一半的条目。每条记录带着它的 REST 数据读取的时间；读取更早（或 `updated_at` 更早）的记录不会覆盖已存的记录，所以对账用较早读出的 issues 列表时，不会盖掉 webhook 刷新写入的新内容。

### 截断时间点

查询都经过一个绑定了仓库和截断时间点的视图，取值是运行上下文的 `RunContext.as_of`：Replay 是目标 issue 的创建时间，live 运行没有截断（索引最近一次同步的样子）。同一个运行里的两个 MCP 工具和提示词候选用的是同一个截断，工具的参数里没有能改动它的字段，多给参数会报错。在截断时间点：

- 之后才创建的条目不存在；`fetch_issue_thread` 对它和对不存在的编号给出相同的回答；
- 标题、标签、状态和关闭原因从当前值出发，按截断之后的改名、标签变化、关闭和重开事件倒推回去；
- 只保留截断之前的评论，以及截断之前就已存在的关联 pull request、关闭关联和引用提交，pull request 的状态取截断时的状态；
- 正文或评论在截断之后被编辑过的，用编辑历史还原截断时的文字；没有编辑历史（GraphQL 没给）或截断时那个版本已被删除的，不返回这段文字，标为“已扣留”。拿不到编辑历史时，最后编辑时间只能按 `updated_at` 估计，所以 `updated_at` 晚于截断的文字一律扣留。任何情况下都不返回当前文字。

搜索在还原后的条目上做（BM25；中文按相邻两个字切分），截断之后才出现的文字既不会命中，也不影响排序。提示词里的候选取与目标 issue 的标题和正文最相近、且早于它创建的 5 个条目，live 运行也只看早于它的条目。

### 输出大小

两个查询工具的每次返回都在 MCP 服务的上限（UTF-8 4000 字节）以内，不靠服务截断：返回只有 JSON 文本、不带 `structuredContent`。`search_issues` 最多返回 10 条，放不下的不返回；`fetch_issue_thread` 分页：第 1 页是标题、状态、标签和关联（列表太长时少列几项，并写明没列出的条数），后面依次是正文和评论，过长的文字分成几段，每页写明总页数、之后还有多少条评论和下一页怎么取。提示词里的重复候选也不超过 4000 字节，每个候选分得同样的篇幅，正文摘录按篇幅缩短。

## 写操作与 Draft

工作流在运行中计划写操作（👀、映射后的标签、评论、以 duplicate 关闭、重新打开），运行成功结束后一并交给写入链路（`kibitzbot.writes.WritePublisher`），这是对 GitHub 写入的唯一入口：

1. **标签核对**：标签名对照仓库此刻已有的标签，仓库里没有的去掉。GitHub 收到不存在的标签会新建它，所以这一步保证 bot 从不新建标签。
2. **阶段闸门**：写入阶段只有两级，从低到高为 `shadow` 和 `publish`。实际写入阶段 = min(profile 的 `write_stage`, 运行时覆盖)，每条写请求发出前都从 SQLite 重新读取（在这条写入需要的读取之后，例如加标签前读 issue 当前的标签），所以 `kibitz project stage` 把覆盖改成 `shadow` 之后，下一次写入就生效：已经发出的写入保留，其后的写入转成 Draft。实际阶段为 `publish` 时写操作直接执行，为 `shadow` 时转成 Draft；标记了“不再关闭”的 issue，以及 bot 关闭过（因而已被 reopen）的 issue，关闭操作一律拒绝。同一次运行已经执行过的写操作不再重复（崩溃后续跑时适用），👀 每个 issue 只加一次。
3. **秘密扫描**（`kibitzbot.secret_scan`）：先扫描这次运行的全部对外文本，即要直接发出的评论、Draft（含渲染好的评论预览和 Verdict）；没有 Draft 时单独扫描 Verdict，所以结论不随写入阶段变化。有写操作要直接执行时，再扫描发布途中降档会转成的 Draft。命中时一条写操作都不执行，工作流把运行记为 `failed`，并通过告警接口（`kibitzbot.alerts`）发出只含模式名和位置的告警。告警对象构造时会对原因再做一次脱敏，任何告警都带不出秘密。
4. **执行与 Draft**：逐条执行并记录，再把转成 Draft 的写操作发到 shadow 仓库：每个 issue 对应一个 Draft issue，之后的运行在它下面追加评论。新建 Draft issue 前先在 SQLite 记下这次尝试和发起它的任务，恢复时按标题找回已建好但未记录的 Draft issue，不重复新建：是本任务建的，就作为本任务的首帖登记；是别的任务建的（那个任务已被取代，例如 reopen 之后），就登记为那个任务的帖子，本任务的 Draft 照常追加在它下面。详见[运维](operations.md#写入阶段)。

**重新打开**：Reporter 回复触发的重新打开任务（任务类型 `reopen`）不运行任何阶段，只把一条重新打开的写操作交给这条链路，照常经过阶段闸门、秘密扫描和写入记录：`publish` 下用更新 issue 状态的接口把 issue 设为打开，`shadow` 下只进 Draft，issue 保持关闭。任务先读 issue 的当前状态：仍然关闭时，GitHub 记录的关闭者必须是 App 自己，否则不发请求、也不进 Draft（触发策略里的“bot 关闭过”包括结果不明的关闭请求，这个请求可能其实没有生效，之后由人关闭）；已经打开的（例如维护者先重新打开了，或者上次请求已执行但回包丢失）不再发请求。issue 打开之后，任务按 issue 时间线上最近一次重新打开的操作者判断是不是 App 自己打开的（维护者抢先打开时，App 的请求不改变状态，时间线上也不会多出 App 的记录），再自己完成“维护者重新打开 bot 关闭的 issue”的那套处理：标记“不再关闭”，清掉会话，结束这个 issue 未完成的分诊任务，排队一次从头开始的分诊。GitHub 为 App 自己的重新打开发来的 `reopened` 事件按 bot 事件忽略，所以这套处理挂在任务上，不依赖这个事件。评论里的 duplicate 提示据此分两种，见[运维](operations.md#评论内容)。

评论由 `kibitzbot.render` 生成：模板骨架加 agent 的说明段，agent 撰写的文字先清洗（代码原样保留；用 GitHub 的 Markdown 解析器 cmark-gfm 核对每段原文读出的代码正好是保留的代码，并对照整条评论和把代码内容换成占位符的副本，有一项不符时各段整段清洗，用反引号或 `~` 写的代码当作普通文字；其余文字只留对 Reporter 的 @、去掉图片和仓库外链接，反引号转义；最后截断到配置的长度）。发出前再用 cmark-gfm 读一遍整条评论，出现图片或指向仓库外的链接时改为整段清洗，仍有就去掉所有标记字符。规则见[运维](operations.md#评论内容)。语言取 profile 的 `reply_language`，没有时取调用方给的语言来源，分诊评论用 Verdict 的 `reply_language`。

所有对 GitHub 的请求都使用 App 签发的安装 token：用 App 私钥签 JWT，换取对应仓库安装的 token（1 小时有效），私钥不离开 Orchestrator 进程。App 没有安装的公开仓库（例如只做 Replay 的项目），用 `[github] public_read_installation` 指定的现有安装的 token 只读公开数据，写操作在发请求前就被拒绝；没有配置时这类仓库读不了（fail closed）。服务、issue 索引和接入命令都经 `kibitzbot.github.GitHubApp` 这一个入口做这个选择，见[运维](operations.md#没有安装-app-的公开仓库)。选择结果按仓库缓存；收到安装事件（`installation`、`installation_repositories`）后，服务的各个 GitHub client 都丢掉缓存，下一次读、写和 clone 认证按新的安装关系重新选择。

## 状态存储

SQLite 保存：事件（按 delivery 去重）、安装关系、issue 状态与会话（含当前 Classification、Follow-up 记录的上下文和关闭时间）、运行队列（含运行类型）、每个阶段的运行记录（模型、用量差值、结果、核查结论、备注）、写操作及其去向、Draft 与评审结论、限流计数、Follow-up 事件（及其去向：已放行、限流、降级、丢弃）和合并窗口、额度读数、c 的样本和队列暂停状态。

App 可以被任何账号安装，别人仓库的投递同样带着正确的签名送达。投递先完整写入、回 202，路由之后，不属于 bot 的投递只留下编号、事件名、时间和处理结果，内容随即清掉：既没有 profile、也不是 shadow 仓库的仓库的事件（结果为 `ignored: no profile`），没有仓库的事件，以及列出的仓库里没有一个属于 bot 的安装事件。安装关系照常记录，别的账号的安装不会改动已接入仓库的安装关系。升级前已存下的 `ignored: no profile` 投递，内容在服务启动时清掉。
