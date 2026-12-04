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
                   └─ issues / issue_comment ─▶ 触发策略 ─▶ 忽略 / 记为 skipped / 限流 / 入队
                                                                    │
                       ┌────────────────────────────────────────────┘
                       ▼
                 全局运行队列（同一时间只跑一个运行，live 先于 Replay）
                       │
                       ▼
                 issue 工作流 ─▶ Phase runner（Classification、Reproduction）
                       │
                       ▼
                 计划写操作（评论已渲染）─▶ 写入链路：标签核对 ─▶ 阶段闸门 ─▶ 秘密扫描
                                                         ├─▶ 执行（目标仓库）
                                                         └─▶ Draft（shadow 仓库）
```

- **接收**：服务只监听 `127.0.0.1`，入口只有 `POST /webhook/github`。`X-Hub-Signature-256` 不对返回 401；同一个 `X-GitHub-Delivery` 第二次到达返回 200，不再处理。事件先写进 SQLite 再返回 202，所以进程在确认之后、处理之前退出，事件也不会丢，重启后照常处理。
- **路由**：读取 GitHub 失败（例如核对标签时网络不通）时，事件留在库里，下一轮再处理。
- **触发策略**是一个纯函数（`kibitzbot.trigger.decide`），输入是事件、issue 当前状态、作者关系、限流计数和 profile，输出是忽略、记为 skipped、开始分诊或限流之一。目前的规则：
  - Maintainer（作者关系为 OWNER、MEMBER 或 COLLABORATOR）开的 issue 默认不分诊，记为 `skipped`；profile 的 `triage_maintainer_issues: true` 可以改变这一点。Maintainer 在 `skipped` 的 issue 下评论并 @kibitzbot 时开始分诊。
  - 已关闭的 issue、pull request 和 bot 自己产生的事件一律忽略。
  - 非 Maintainer 每人在滚动 1 小时内最多触发 3 次，新 issue 也计入；次数按 GitHub 登录名跨所有接入仓库合计。是否豁免看事件所在仓库里的作者关系：在某个仓库是 Maintainer，那里的触发不计数、不受限；在别的仓库不是 Maintainer，那里的触发计入同一个合计。超出时不运行、不回复，只记录。
  - bot 关闭过的 issue 被 reopen：永久标记“不再关闭”，清掉原来的会话，从头重新分诊。这一步不受限流约束，因为标记之后 bot 不会再关闭它，同一个 issue 只会发生一次。其他人关闭后又 reopen 的 issue 不触发分诊。
- **👀**：触发策略决定开始分诊时，事件处理当场就加 👀（实际阶段允许时），不等运行结束；加失败或阶段不够时，由这次运行的写入补上或列进 Draft。
- **队列**存在 SQLite 里。同一时间只有一个运行；持有运行锁的进程才执行运行，所以 `serve` 和 `kibitz retry` 同时存在时也不会并发。live 任务排在 Replay 任务之前。
- **额度与暂停**（`kibitzbot.quota_guard.QuotaGuard`）：每个任务入队时带一个运行类型（`kibitzbot.quota.RunType`：新 issue、Reporter 或 Maintainer 的 Follow-up、第三方 Follow-up、Replay 修复前、Replay 修复后）。取任务前先读一次额度，这次读数也是 Quota reserve 闸门（纯函数 `kibitzbot.quota.gate`）的输入：受闸门约束的任务不满足条件时留在队列里，后面的任务照常执行。运行结束后再读一次，用前后差值更新该运行类型的 c。登录失效或某个额度池为 0 时队列整体暂停，暂停状态存在 SQLite 里，条件解除后自动恢复。规则见[运维](operations.md#quota-reserve)。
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
```

- Reproduction 续接 Classification 的会话。
- **profile 没有可执行平台**（v1 只有 `linux` 可以执行）而 Classification 认为需要复现时，不进入 Reproduction：所需平台取 profile 声明的平台，静态内容取 Classification 的 `static_findings` 和 `code_refs`。只有 Phase runner 交来的静态证据核对（`audit`）为 `passed` 时才出 `platform_unavailable` 报告；否则 issue 进入 `failed`，不产生任何写操作。
- **复现核查不通过**时，Verdict 已降级为 `not_reproduced`，照常出报告，核查结论记录在运行记录里。
- **阶段失败**只看 `PhaseOutcome.error_kind`。失败的运行不产生任何写操作或 Draft：
  - `auth_failed`、`quota_exhausted`：事件不终结，运行回到队列，issue 回到 `queued`，会话保留，下次从未完成的阶段继续；同时队列暂停，直到重新登录或额度重置；
  - 其他错误（超时、Soft denial、schema 不符、运行环境错误等）：先立即重读一次额度。某个池为 0（或读额度时提示登录）时按上一条处理，因为额度耗尽时 agy 的错误文本未知，判断不依赖文本；否则 issue 进入 `failed`，失败原因记录下来，可以用 `kibitz retry` 重跑。判定点是 `kibitzbot.workflow.failure_disposition`。
  - Verdict 即使没有报错，也要再按该阶段的 schema 校验一次，不符时按 `schema_invalid` 处理。
- 运行开始时 issue 已经关闭的，不再分诊，记为 `skipped`。
- 标记了“不再关闭”的 issue 再被判为 duplicate 时，关闭被拒绝，状态记为 `reported`。
- 写入前的秘密扫描命中时，这次运行的写操作一条都不执行，issue 进入 `failed`。
- `stopped` 状态属于 Follow-up（Maintainer 表示“有意设计”或“不是问题”）。

### 崩溃恢复

每个阶段的 Verdict 一完成就写进运行记录，会话 ID 存在 issue 上。服务重启后，上次没跑完的运行回到队列，从第一个还没有 Verdict 的阶段继续，并续接原来的会话。

## 写操作与 Draft

工作流在运行中计划写操作（👀、映射后的标签、评论、以 duplicate 关闭），运行成功结束后一并交给写入链路（`kibitzbot.writes.WritePublisher`），这是对 GitHub 写入的唯一入口：

1. **标签核对**：标签名对照仓库此刻已有的标签，仓库里没有的去掉。GitHub 收到不存在的标签会新建它，所以这一步保证 bot 从不新建标签。
2. **阶段闸门**：实际写入阶段 = min(profile 的 `write_stage`, 运行时覆盖)，每次发布时从 SQLite 读取，所以 `kibitz project stage` 改了覆盖之后，下一次写入就生效。需要的阶段不高于实际阶段的写操作直接执行，高于的转成 Draft；标记了“不再关闭”的 issue 的关闭操作一律拒绝。同一次运行已经执行过的写操作不再重复（崩溃后续跑时适用），👀 每个 issue 只加一次。
3. **秘密扫描**（`kibitzbot.secret_scan`）：先扫描这次运行的全部对外文本，即要直接发出的评论、Draft（含渲染好的评论预览和 Verdict）；没有 Draft 时单独扫描 Verdict，所以结论不随写入阶段变化。命中时一条写操作都不执行，工作流把运行记为 `failed`，并通过告警接口（`kibitzbot.alerts`）发出只含模式名和位置的告警。告警对象构造时会对原因再做一次脱敏，任何告警都带不出秘密。
4. **执行与 Draft**：逐条执行并记录，再把转成 Draft 的写操作发到 shadow 仓库：每个 issue 对应一个 Draft issue，之后的运行在它下面追加评论。详见[运维](operations.md#写入阶段)。

评论由 `kibitzbot.render` 生成：模板骨架加 agent 的说明段，agent 撰写的文字先清洗（只留对 Reporter 的 @、去掉图片和仓库外链接、截断到配置的长度）。语言取 profile 的 `reply_language`，没有时取调用方给的语言来源，分诊评论用 Verdict 的 `reply_language`。

所有对 GitHub 的请求都使用 App 签发的安装 token：用 App 私钥签 JWT，换取对应仓库安装的 token（1 小时有效），私钥不离开 Orchestrator 进程。

## 状态存储

SQLite 保存：事件（按 delivery 去重）、安装关系、issue 状态与会话、运行队列（含运行类型）、每个阶段的运行记录（模型、用量差值、结果、核查结论）、写操作及其去向、Draft 与评审结论、限流计数、额度读数、c 的样本和队列暂停状态。
