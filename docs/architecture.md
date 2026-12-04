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
                 计划写操作 ─▶ Draft（shadow 仓库）
```

- **接收**：服务只监听 `127.0.0.1`，入口只有 `POST /webhook/github`。`X-Hub-Signature-256` 不对返回 401；同一个 `X-GitHub-Delivery` 第二次到达返回 200，不再处理。事件先写进 SQLite 再返回 202，所以进程在确认之后、处理之前退出，事件也不会丢，重启后照常处理。
- **路由**：读取 GitHub 失败（例如核对标签时网络不通）时，事件留在库里，下一轮再处理。
- **触发策略**是一个纯函数（`kibitzbot.trigger.decide`），输入是事件、issue 当前状态、作者关系、限流计数和 profile，输出是忽略、记为 skipped、开始分诊或限流之一。目前的规则：
  - Maintainer（作者关系为 OWNER、MEMBER 或 COLLABORATOR）开的 issue 默认不分诊，记为 `skipped`；profile 的 `triage_maintainer_issues: true` 可以改变这一点。Maintainer 在 `skipped` 的 issue 下评论并 @kibitzbot 时开始分诊。
  - 已关闭的 issue、pull request 和 bot 自己产生的事件一律忽略。
  - 非 Maintainer 每人在滚动 1 小时内最多触发 3 次，新 issue 也计入；次数按 GitHub 登录名跨所有接入仓库合计。是否豁免看事件所在仓库里的作者关系：在某个仓库是 Maintainer，那里的触发不计数、不受限；在别的仓库不是 Maintainer，那里的触发计入同一个合计。超出时不运行、不回复，只记录。
- **队列**存在 SQLite 里。同一时间只有一个运行；持有运行锁的进程才执行运行，所以 `serve` 和 `kibitz retry` 同时存在时也不会并发。live 任务排在 Replay 任务之前。

## issue 状态机

每个 issue 一个状态：`skipped`、`queued`、`classifying`、`reproducing`、`reported`、`needs-info`、`closed-duplicate`、`stopped`、`failed`。新 issue 的生命周期：

```text
queued ─▶ classifying ─┬─▶ closed-duplicate   Classification 判为 duplicate 且指明原 issue
                       ├─▶ reported           不需要复现
                       ├─▶ reported / failed  需要复现，但 profile 没有可执行的平台（见下）
                       └─▶ reproducing ─┬─▶ reported     reproduced / not_reproduced / platform_unavailable
                                        └─▶ needs-info   复现缺信息
任一阶段失败 ─▶ failed，或者（auth_failed、quota_exhausted）回到 queued
```

- Reproduction 续接 Classification 的会话。
- **profile 没有可执行平台**（v1 只有 `linux` 可以执行）而 Classification 认为需要复现时，不进入 Reproduction：所需平台取 profile 声明的平台，静态内容取 Classification 的 `static_findings` 和 `code_refs`。只有 Phase runner 交来的静态证据核对（`audit`）为 `passed` 时才出 `platform_unavailable` 报告；否则 issue 进入 `failed`，不产生任何写操作。
- **复现核查不通过**时，Verdict 已降级为 `not_reproduced`，照常出报告，核查结论记录在运行记录里。
- **阶段失败**只看 `PhaseOutcome.error_kind`。失败的运行不产生任何写操作或 Draft：
  - `auth_failed`、`quota_exhausted`：事件不终结，运行回到队列，issue 回到 `queued`，会话保留，下次从未完成的阶段继续；
  - 其他错误（超时、Soft denial、schema 不符、运行环境错误等）：issue 进入 `failed`，失败原因记录下来，可以用 `kibitz retry` 重跑。
  - Verdict 即使没有报错，也要再按该阶段的 schema 校验一次，不符时按 `schema_invalid` 处理。
- 运行开始时 issue 已经关闭的，不再分诊，记为 `skipped`。
- `stopped` 状态属于 Follow-up（Maintainer 表示“有意设计”或“不是问题”）。

### 崩溃恢复

每个阶段的 Verdict 一完成就写进运行记录，会话 ID 存在 issue 上。服务重启后，上次没跑完的运行回到队列，从第一个还没有 Verdict 的阶段继续，并续接原来的会话。

## 写操作与 Draft

工作流在运行中计划写操作（👀、映射后的标签、评论、以 duplicate 关闭），运行成功结束后一次性发布。目前所有写操作都转成 Draft，发到私有的 shadow 仓库：每个 issue 对应一个 Draft issue，之后的运行在它下面追加评论。详见[运维](operations.md#shadow-mode)。

所有对 GitHub 的请求都使用 App 签发的安装 token：用 App 私钥签 JWT，换取对应仓库安装的 token（1 小时有效），私钥不离开 Orchestrator 进程。

## 状态存储

SQLite 保存：事件（按 delivery 去重）、安装关系、issue 状态与会话、运行队列、每个阶段的运行记录（模型、用量差值、结果、核查结论）、写操作及其去向、Draft 与评审结论、限流计数。
