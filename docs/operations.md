# 运维

## 配置

服务和 CLI 读取同一个 TOML 配置文件：`--config <path>`，或环境变量 `KIBITZ_CONFIG`，默认是当前目录的 `kibitz.toml`。相对路径相对于配置文件所在目录，`~` 展开为运行服务的用户的家目录。

```toml
database = "state/kibitz.db"          # SQLite 状态库；同目录下的 kibitz.db.lock 是运行锁
profiles_dir = "profiles"             # Project profile 目录（*.yaml）
clone_pool = "/srv/kibitz/clones"     # 各仓库的 clone 池，按 <owner>/<name> 存放
port = 8787                           # 只监听 127.0.0.1
poll_seconds = 30                     # 没有 webhook 唤醒时多久检查一次队列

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
| `kibitz status` | 已加载和被拒绝的 profile、运行中和排队的任务、各 issue 的状态和失败原因 |
| `kibitz drafts` | 每个 Draft 对应的原 issue、shadow 仓库里的编号、帖子数和最近一次评审结论 |
| `kibitz retry <owner/name>#<n>` | 为一个 issue 排一次分诊，不经过触发策略 |

`retry` 先把任务写进队列。如果没有别的进程持有运行锁（例如 `serve` 没在运行），它自己执行队列，结束时打印 issue 的状态和 Draft 位置；否则只打印任务编号，由正在运行的 `serve` 在下一次检查队列时执行。`failed` 的 issue 用 `retry` 重跑。

## Project profile 的核对

profile 加载时先核对格式：未知字段、缺少必填字段、取值不合法，或者两个文件声明同一个仓库，这个 profile 都不会被使用，`kibitz status` 会列出原因。第一次处理某个仓库的事件之前，还要核对 profile 映射的标签在仓库里都存在；缺少标签时项目暂停，它的事件被忽略、任务记为 `failed`，修好之后再次使用时会重新核对。

## Shadow mode

Shadow mode 下 bot 照常处理事件，但不往目标仓库写任何东西。目前所有项目都处于 Shadow mode：每次运行计划的写操作（👀、标签、评论、以 duplicate 关闭）都转成 Draft，发到配置的 shadow 仓库。

- 每个 issue 对应 shadow 仓库里的一个 Draft issue，标题形如 `Draft: <owner/name> issue <n>`。第一次运行的内容是 Draft issue 的正文，之后的运行在下面追加评论。
- Draft 包括：原 issue 的引用、待执行的写操作（以及每项写操作需要的写入阶段）、各阶段的 Verdict 和核查结论。
- 原 issue 的引用写在代码格式里，原 issue 标题和 Verdict 放在代码块里，GitHub 不会因此生成链接、@ 提及或交叉引用，原 issue 的时间线上不会出现任何痕迹。
- 失败的运行不产生 Draft。
- **评审**：运营者在 Draft issue 下回复一条只有 `可以`（通过）或 `撤回`（撤回）的评论，结论记在当时最新的那份 Draft 帖子上，`kibitz drafts` 显示最近的结论。其他账号的评论、其他内容的评论都被忽略。shadow 仓库的事件只用来收评审，不会触发分诊。
