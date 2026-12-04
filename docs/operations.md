# 运维

## 配置

服务和 CLI 读取同一个 TOML 配置文件：`--config <path>`，或环境变量 `KIBITZ_CONFIG`，默认是当前目录的 `kibitz.toml`。相对路径相对于配置文件所在目录，`~` 展开为运行服务的用户的家目录。

```toml
database = "state/kibitz.db"          # SQLite 状态库；同目录下的 kibitz.db.lock 是运行锁
profiles_dir = "profiles"             # Project profile 目录（*.yaml）
clone_pool = "/srv/kibitz/clones"     # 各仓库的 clone 池，按 <owner>/<name> 存放
port = 8787                           # 只监听 127.0.0.1
poll_seconds = 30                     # 没有 webhook 唤醒时多久检查一次队列
explanation_limit = 2000              # 评论里 agent 撰写的每段文字最多保留的字符数

[github]
app_id = 123456
private_key_file = "~/.config/kibitzbot/github-app/private-key.pem"
webhook_secret_file = "~/.config/kibitzbot/github-app/webhook-secret"
# api_url = "https://api.github.com"
# app_slug = "kibitzbot"              # bot 账号为 <slug>[bot]，@<slug> 触发分诊

[shadow]
repo = "<owner>/kibitzbot-shadow"     # 接收 Draft 的私有仓库
operator = "<运营者的 GitHub 登录名>"   # 只有这个账号的回复算评审

[runner]
kind = "fake"                         # Phase runner 的实现
script = "runner-script.yaml"         # fake runner 回放的阶段结果
```

App 私钥和 webhook secret 只存放在各自的文件里，权限 600，只有运行服务的用户能读；配置里只写位置。

`[runner] kind = "fake"` 使用工作流 fake runner，按 `script` 文件的顺序回放阶段结果，格式见 `kibitzbot.testing.runner_script`。它只用于受控的测试和冒烟，内容必须是合成的。

## 命令

| 命令 | 作用 |
|---|---|
| `kibitz serve` | 启动 webhook 服务（`127.0.0.1:<port>`，入口 `POST /webhook/github`）和运行队列 |
| `kibitz status` | 已加载和被拒绝的 profile 及各项目的实际写入阶段、运行中和排队的任务、各 issue 的状态和失败原因 |
| `kibitz drafts` | 每个 Draft 对应的原 issue、shadow 仓库里的编号、帖子数和最近一次评审结论 |
| `kibitz retry <owner/name>#<n>` | 为一个 issue 排一次分诊，不经过触发策略 |
| `kibitz project stage <owner/name> <stage>` | 设置项目写入阶段的运行时覆盖（急停开关），见[写入阶段](#写入阶段) |

`retry` 先把任务写进队列。如果没有别的进程持有运行锁（例如 `serve` 没在运行），它自己执行队列，结束时打印 issue 的状态和 Draft 位置；否则只打印任务编号，由正在运行的 `serve` 在下一次检查队列时执行。`failed` 的 issue 用 `retry` 重跑。

## Project profile 的核对

profile 加载时先核对格式：未知字段、缺少必填字段、取值不合法，或者两个文件声明同一个仓库，这个 profile 都不会被使用，`kibitz status` 会列出原因。第一次处理某个仓库的事件之前，还要核对 profile 映射的标签在仓库里都存在；缺少标签时项目暂停，它的事件被忽略、任务记为 `failed`，修好之后再次使用时会重新核对。

## 写入阶段

bot 对目标仓库的写操作分四级开放，从低到高：

| 阶段 | 直接执行的写操作 |
|---|---|
| `shadow` | 无，全部转成 Draft |
| `labels` | 👀、标签 |
| `comments` | 👀、标签、评论 |
| `close-duplicates` | 👀、标签、评论、以 duplicate 关闭 |

- 每个项目在 profile 的 `write_stage` 里声明阶段。**实际阶段**是 profile 的阶段和运行时覆盖中较低的那个，永远不会高于 profile。`kibitz status` 对每个项目显示实际阶段、profile 阶段和覆盖。
- 高于实际阶段的写操作不执行，转成 Draft，发到 shadow 仓库（见 [Shadow mode](#shadow-mode)）。同一次运行里已经执行的写操作也列在 Draft 里，方便对照。
- 👀 在收到触发分诊的事件时就加上，不等运行结束；实际阶段低于 `labels` 时它出现在这次运行的 Draft 里。
- 标签只用 profile 映射过、仓库里也确实存在的标签；`needs-info` 状态按 profile 中 `needs-info` 的映射打标签。没有映射的不打；映射了但写入时仓库里已经没有的标签也不打，bot 从不新建标签。
- 以 duplicate 关闭时 `state_reason` 为 `duplicate`。bot 关闭过的 issue 被 reopen 后，bot 从头重新分诊（新的会话），并永久标记“不再关闭”：之后对它的任何关闭都被拒绝并记录下来；这次运行有 Draft 时，Draft 把它列为被拒绝的写操作。
- 把项目调到 `shadow` 以上之前，要先满足 Replay 和 Draft 评审的退出条件。私有的测试沙盒仓库可以在受控测试时临时调高，测完恢复成 `shadow`；生产项目不为测试上调。

### 急停开关

```bash
kibitz project stage <owner/name> shadow
```

运行时覆盖存在 SQLite 里，从下一次写入起生效，不需要重启 `serve`。覆盖可以设成任何阶段，但实际阶段不会高于 profile：例如 profile 是 `labels`、覆盖设成 `close-duplicates`，实际阶段仍是 `labels`。急停之后要恢复，就把覆盖设回 profile 的阶段：

```bash
kibitz project stage <owner/name> close-duplicates   # 与 profile 的 write_stage 相同
```

命令输出设置后的实际阶段，例如 `<owner/name>: write stage shadow (profile close-duplicates, override shadow)`。

## 评论内容

bot 在 issue 下只发一条评论。评论的骨架由模板生成：Classification（bug 附优先级）、复现结论与可以重跑的命令和关键输出（复现核查没通过时不列命令）、当前平台无法复现时所需的平台和静态检查内容、需要补充的信息、重复或已修复的指向。骨架标题有中文和英文两套，其他语言用英文标题；语言取 profile 的 `reply_language`，没有时取 Verdict 的 `reply_language`。

agent 撰写的文字（说明段、复现摘要、静态检查内容等）放进评论前会清洗：

- 只保留对 Reporter 的 @，其他 @ 去掉 `@` 符号；
- 去掉图片；
- 指向目标仓库以外的链接只保留文字，裸链接直接去掉；对其他仓库的引用（`owner/name#12`）改成代码格式，不生成链接；
- 每段最多保留 `explanation_limit` 个字符（默认 2000），超出部分截断并以 `…` 结尾。

## 写入前的秘密扫描

每次运行的写操作执行之前，先扫描这次运行的全部对外文本：评论、Draft，以及各阶段的 Verdict。扫描的模式有 Google OAuth token（`ya29.`、`1//`）、GitHub token（`ghs_`、`ghp_`、`github_pat_` 等）、PEM 私钥头和 Uptime Kuma push 地址（路径含 `/api/push/`）。

命中任何一项时，这次运行的写操作一条都不执行，Draft 也不发（收到事件时已经加上的 👀 不含文字，不在此列）；issue 记为 `failed`，失败原因只写模式名和位置。同时发出一条告警，告警原因同样只含模式名和位置，不含秘密本身；目前告警写进服务日志（`ERROR` 级别）。处理完泄露的来源后，用 `kibitz retry` 重跑。

## Shadow mode

Shadow mode 是写入阶段为 `shadow` 的项目所处的模式：bot 照常处理事件，但不往目标仓库写任何东西，每次运行计划的写操作（👀、标签、评论、以 duplicate 关闭）都转成 Draft，发到配置的 shadow 仓库。实际阶段高于 `shadow` 时，只有超出阶段的那部分写操作转成 Draft。

- 每个 issue 对应 shadow 仓库里的一个 Draft issue，标题形如 `Draft: <owner/name> issue <n>`。第一次运行的内容是 Draft issue 的正文，之后的运行在下面追加评论。
- Draft 包括：原 issue 的引用、实际写入阶段、待执行的写操作（以及每项写操作需要的写入阶段；评论是渲染好的全文）、已执行和被拒绝的写操作、各阶段的 Verdict 和核查结论。
- 原 issue 的引用写在代码格式里，原 issue 标题、渲染好的评论和 Verdict 放在代码块里，GitHub 不会因此生成链接、@ 提及或交叉引用，原 issue 的时间线上不会出现任何痕迹。
- 失败的运行不产生 Draft。
- **评审**：运营者在 Draft issue 下回复一条只有 `可以`（通过）或 `撤回`（撤回）的评论，结论记在当时最新的那份 Draft 帖子上，`kibitz drafts` 显示最近的结论。其他账号的评论、其他内容的评论都被忽略。shadow 仓库的事件只用来收评审，不会触发分诊。
