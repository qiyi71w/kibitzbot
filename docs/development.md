# 开发与测试

## 环境

- Python 3.12，依赖由 [uv](https://docs.astral.sh/uv/) 管理。
- 安装依赖：`uv sync`。命令行入口是 `uv run kibitz`。

## 项目布局

| 路径 | 内容 |
|---|---|
| `src/kibitzbot/context.py` | 运行上下文 `RunContext`（live / replay） |
| `src/kibitzbot/profile.py` | Project profile 数据模型 |
| `src/kibitzbot/verdict.py` | 三种 Verdict 的数据类、JSON Schema 与解析 |
| `src/kibitzbot/harness/` | Harness 接缝 `run_phase` / `PhaseResult`，`agy.py` 是 agy 的实现 |
| `src/kibitzbot/runner.py` | Phase runner 接缝 `run` / `PhaseOutcome` |
| `src/kibitzbot/runtime/` | 真实的 Phase runner 与运行环境：容器、MCP 服务与执行记录、生成的 agy 配置、镜像定义（`images/`）、清理、静态证据核查与复现核查 |
| `src/kibitzbot/prompts/` | 各阶段提示词模板 |
| `src/kibitzbot/service.py` | webhook 接收、事件路由、运行队列、`serve` |
| `src/kibitzbot/trigger.py` | 触发策略（纯函数） |
| `src/kibitzbot/workflow.py`、`workflow_state.py` | issue 状态机与分诊工作流 |
| `src/kibitzbot/drafts.py` | 写操作与 Draft 的格式和发布 |
| `src/kibitzbot/writes.py` | 写入链路：标签核对、写入阶段闸门、秘密扫描、执行写操作、转成 Draft |
| `src/kibitzbot/render.py` | 评论模板与清洗 |
| `src/kibitzbot/secret_scan.py` | 写前秘密扫描 |
| `src/kibitzbot/alerts.py` | 告警接口与记录用的实现 |
| `src/kibitzbot/quota.py` | Quota reserve 公式、运行类型、c 的滚动平均（纯函数） |
| `src/kibitzbot/quota_guard.py` | 额度读取、队列暂停与恢复、c 的样本 |
| `src/kibitzbot/heartbeat.py` | 服务健康判定、Uptime Kuma 推送与告警通道 |
| `src/kibitzbot/github.py` | GitHub 访问的唯一入口：以 App 身份调用 REST（issue 索引另用 GraphQL 读编辑历史）；没有安装 App 的公开仓库用配置的公开只读安装读取 |
| `src/kibitzbot/index/` | issue 索引：存储、按截断时间还原、从 GitHub 同步（webhook 刷新与对账）、搜索、MCP 查询工具和提示词查重候选 |
| `src/kibitzbot/replay/` | Replay：样本选取（修复 PR 与修复前、修复后两个版本）、受限 clone 的构造与核验、Replay 任务的工作流、打分与 `replay report` |
| `src/kibitzbot/profiles.py` | Project profile 的 YAML 加载与校验 |
| `src/kibitzbot/onboarding.py` | 接入：收集仓库事实，生成 profile 草稿、镜像骨架和事实报告 |
| `src/kibitzbot/store.py` | SQLite 状态存储 |
| `src/kibitzbot/config.py` | 服务配置 |
| `src/kibitzbot/testing/` | 测试替身：两种 fake、fake GitHub、webhook 构造、额度 fake、Kuma 接收端、运行环境冒烟用的 profile |
| `profiles/` | 各接入仓库的 Project profile；`profiles/images/<名称>/` 是 Exec 镜像定义（`Dockerfile`、出网白名单 `egress.txt`） |
| `tests/fixtures/agy/` | Harness fake 回放的 agy 录制片段及其[来源说明](../tests/fixtures/agy/README.md) |
| `tests/fixtures/github/` | `profile draft` 测试用的录制仓库元数据及其[来源说明](../tests/fixtures/github/README.md) |

## 检查

```bash
uv run ruff check
uv run ruff format --check
uv run pytest
```

`pytest` 默认只跑 fixture 测试，不启动真实的 agy 或容器，也不需要任何凭据。CI 在每个 pull request 上执行这三条命令。运行环境的 Phase runner 用 fake 后端测试：真实的 worktree、启动器和 `AgyHarness`，容器换成回放录制的 Harness fake。

### 容器运行环境

`KIBITZ_DOCKER=1 uv run pytest tests/test_runtime_docker.py` 在本机 Docker 上跑一遍完整的运行环境：两个 internal 网络、出网代理、MCP 中继、Exec container，Harness 换成测试镜像里的 fake agy（`tests/fixtures/docker/fake-harness/`）。它检查 MCP 握手和执行记录、凭据写回存储、会话文件跨运行续接、Replay 的 Reproduction 在新 worktree 和新 Exec container 里重跑声称的命令（agent 以容器用户写下的文件进入补丁），工作区定制目录在两个容器里都是删不掉、改不了名、写不进的空挂载点（checkout 里这些路径是符号链接、文件或带内容的目录时也一样），以及运行结束后不留下容器、网络和运行目录。另有一个用例走服务的完整路径：按配置（`[runner] kind = "container"`）选出真实 Phase runner，`kibitz retry` 把合成 issue 排进队列并由队列执行，clone 池从本地 bare repo fetch，两个阶段都在容器里跑完，Draft 发到 fake GitHub。还检查容器里读额度（凭据存储为空时 agy 提示登录）和 `credentials install --from-volume` 的复制。不调用模型，只需要基础镜像 `python:3.12-slim`。运行环境相关的用例各跑两种布局：服务自己的 Docker，以及服务和 rootless daemon 分属两个用户、运行区经组共享（`shared_group`）；后者只在 rootless daemon 上跑，rootful Docker 上跳过，部署时的跑法见[安装](install.md#9-隔离检查)。基础镜像里没有 git，检查 Exec container 里 git 能读 checkout 历史的用例要用环境变量 `KIBITZ_DOCKER_GIT_IMAGE` 指定一个 daemon 上已有、带 git 的镜像，不设时跳过。

## 两种 fake

两者测不同的层，不能互相替代。

**Harness fake**（`kibitzbot.testing.fake_agy`）是一个代替 `agy` 的进程，回放一次录制好的 agy 运行：stdout、stderr 和日志片段。把它作为 `agy_command` 交给 `AgyHarness`，测的是 adapter 本身：参数怎么拼、输出怎么解析、Soft denial 和登录失效怎么判定、用量差值怎么算。

```python
from kibitzbot.harness.agy import AgyHarness
from kibitzbot.testing.fake_agy import fake_agy_command

harness = AgyHarness(
    home=tmp_path / "home",
    log_dir=tmp_path / "logs",
    agy_command=fake_agy_command(Path("tests/fixtures/agy/soft-deny-default-mode")),
)
```

新增录制时，在 `tests/fixtures/agy/` 下建一个目录，放 `stdout`、`stderr`、可选的 `agy.log` 和 `meta.json`（`exit_code`，可选 `delay_seconds`）。agy 的原始输出和日志含账号邮箱与本机路径，入库前必须去敏，并在来源说明里写明来源和条件。

**工作流 fake runner**（`kibitzbot.testing.fake_runner.FakePhaseRunner`）实现 Phase runner 接口，按顺序回放预先写好的 `PhaseOutcome`，供 Phase runner 之上的代码（工作流、触发、写入）测试使用。每一项写明期望的阶段；被调用的阶段不符或脚本用完时，测试失败。`succeeded`、`audit_failed`、`failed` 分别构造成功、核查不通过（Verdict 降级为 `not_reproduced`）和阶段失败三类结果。示例见 `tests/test_fake_runner.py`。

```python
runner = FakePhaseRunner(
    [
        (Phase.CLASSIFICATION, succeeded(classification_verdict())),
        (Phase.REPRODUCTION, audit_failed(reproduction_verdict())),
    ]
)
```

判断阶段是否失败只看 `PhaseOutcome.error_kind`；核查不通过不算失败。

## 服务层的测试

服务层（webhook、触发、队列、状态机、Draft）的测试从公开入口驱动：签名过的 webhook、`kibitz retry`、fake GitHub 和工作流 fake runner，断言 issue 状态、Draft 和发往 GitHub 的写请求。共用的搭建在 `tests/conftest.py`：`Env.start(script)` 在同一个 SQLite 文件上新建一套服务对象，再调用一次就相当于进程重启。

- **fake GitHub**（`kibitzbot.testing.fake_github.FakeGitHub`）是内存里的 GitHub REST API：按 App 公钥校验 JWT，仓库请求必须带覆盖该仓库的安装 token，所有对仓库的写请求记在 `writes` 里。它支持 bot 用到的写操作：建 issue、评论、加 reaction、加标签、关闭和重新打开 issue（`PATCH`，关闭时带 `state_reason`，并把 `closed_by` 记为 App；测试模拟别人关闭时自己设置 `state` 和 `closed_by`）；和真实 GitHub 一样，加一个仓库里没有的标签会新建这个标签，所以测试能看出 bot 是否新建了标签。`labels_of`、`reactions_of`、`comments_of` 读出 issue 上的结果。`transport()` 交给 `GitHubApp(transport=...)`；`serve_http(fake)` 在本机随机端口上提供同一个 fake，给只接受 base URL 的场景（例如通过配置文件的 `api_url` 跑 CLI）。`generate_app_key()` 生成测试用的 App 密钥对。`add_repo(..., installation_id=None)` 表示 App 没有安装；`public=True` 的仓库允许任何安装的 token 只读（GET 和 GraphQL），对应 `[github] public_read_installation`。`FakeRepo` 的 `files`、`languages`、`label_descriptions`、`fork_of` 供 `profile draft` 读取（默认分支的文件列表、blob、语言和标签说明）。
- **issue 索引的读取**：`FakeGitHub.put_item(repo, issue, timeline, thread)` 给一个 issue 或 pull request 设置 REST 返回的 JSON、timeline 和 GraphQL `issueOrPullRequest` 对象（`thread=None` 时 GraphQL 不给数据）；issues 列表和真实 GitHub 对没有 Pull requests 权限的 App 一样，只列 issue。GraphQL 的评论、timeline 和编辑历史按 `graphql_page_size`（默认 100）分页返回，调小它就能测多页的线程；`graphql_unavailable` 里列出的查询（按操作名：`Thread`、`ThreadComments`、`ThreadTimeline`、`ThreadEdits`、`CommentEdits`）只返回错误、不给数据。`rate_remaining` 让响应带上按 `core`、`graphql` 倒数的 `X-RateLimit-*` 头，重置时间是 `rate_clock`（默认当前时间）之后一分钟；把同一个假时钟交给 `GitHubApp(rate_clock=...)` 和 `IndexSync(sleep=...)`，额度下限的测试就不用真的等待。`revoked` 记录被撤销 token 的安装。截断边界的测试在 `tests/test_issue_index.py`：同一个截断之前的线程在截断之后发生各种变化，分别断言提示词候选和两个 MCP 工具都看不到。
- **告警**：`kibitzbot.alerts.RecordingAlerter` 把告警记在 `alerts` 里，测试通过 `Env.alerter` 断言告警内容。
- **写入阶段**：`Env.set_profile(stage=...)` 改写测试 profile 的写入阶段，下一次 `Env.start` 生效；运行时覆盖用 `kibitz project stage` 设置，`conftest.write_config` 生成 CLI 用的配置。
- **webhook 构造**（`kibitzbot.testing.webhooks`）生成带签名的 delivery 和常用事件的 payload。
- **runner 脚本**（`kibitzbot.testing.runner_script`）从 YAML 读出工作流 fake runner 的脚本，供 `[runner] kind = "fake"` 的 `serve` 和 `retry` 使用。
- **额度 fake**（`kibitzbot.testing.fake_quota.FakeQuotaReader`）代替 `agy usage --json`：`reading` 是每次读取返回的读数，`then(...)` 让接下来的几次读取按顺序返回指定读数；`quota_reading` 构造两个池的读数，`login_required` 构造登录失效。赋给 `Env.quota` 后，下一次 `Env.start` 生效；`Env.quota` 为 `None` 时不读额度。
- **Kuma 接收端**（`kibitzbot.testing.kuma.serve_kuma`）在本机随机端口上模拟 Kuma 的 push 监控，`pushes` 记录每次心跳的 `status` 和 `msg`。`Env.start(alerter=KumaAlerter(KumaPush(kuma.url)))` 让暂停立即推送 down，`Orchestrator.beat(push)` 推送一次心跳。
- **CLI 读额度**：`[quota] agy_command` 可以指向 Harness fake（`python -m kibitzbot.testing.fake_agy --recording tests/fixtures/agy/usage-json`），`kibitz status` 就回放录制的 `agy usage --json`。
- **Replay**：`tests/test_replay.py` 用本地 git 历史（修复分支经 merge 提交合入，之后还有新提交、标签和分支）和直接写入 `IndexStore` 的 issue、PR 记录驱动 `Orchestrator.queue_replay` 与队列。大多数用例用工作流 fake runner；检查运行记录的用例用真实的 `ContainerPhaseRunner` 加 fake 后端，断言每次运行（含第二步重跑）的 worktree 都来自该任务的受限 clone、只看得到截断提交及其祖先。
- **端到端场景**（`kibitzbot.testing.scenario.Scenario`，用例在 `tests/test_scenarios.py`）：在一个目录里搭好 `serve` 需要的全部东西，按 `kibitz.toml` 用 `build_orchestrator` 在进程内建出服务：fake GitHub（目标仓库和 shadow 仓库，以及一个已关闭的早先 issue）、签名投递、工作流 fake runner 的脚本、Harness fake 回放的 `agy usage --json`（`set_quota` 决定读数）、本地 git 远端；第一次 `start` 时从 fake GitHub 对账建好 issue 索引。`serving` 改为在单独的进程里运行真正的 `kibitz serve`：它持有运行锁，经 HTTP 接收签名投递、经本地 HTTP 访问 fake GitHub，期间 CLI 命令（`kibitzbot.cli.main`）在同一份配置上运行；`prepare_onboarding` 加一个服务没有 profile 的仓库（一个由合并的 PR 修复的已关闭 issue 及对应的 git 历史）和它的候选 profile 目录；`hold` 让 fake GitHub 暂缓回答某个请求，用来在服务正忙着某个任务时做别的操作。不需要 Docker 和 agy 登录，进 CI。

## 真实 Harness 测试

`tests/test_real_agy.py` 启动本机真实的 agy，默认跳过。三个用例：

1. 在一个合成的小仓库上做 Classification，得到符合 schema 的 Verdict（消耗额度）；
2. 让 agent 执行一条需要审批的命令，结果被识别为 `soft_denied`（消耗少量额度）；
3. HOME 里没有凭据时返回 `auth_failed`（不消耗额度；agy 会先等待浏览器登录约 60 秒）。

```bash
KIBITZ_REAL_AGY=1 \
KIBITZ_AGY_CREDENTIAL="$HOME/.gemini/antigravity-cli/antigravity-oauth-token" \
KIBITZ_REAL_AGY_DIR="$HOME/kibitz-real-agy" \
uv run pytest -s tests/test_real_agy.py
```

| 变量 | 作用 |
|---|---|
| `KIBITZ_REAL_AGY=1` | 开启真实测试 |
| `KIBITZ_AGY_BIN` | agy 可执行文件，默认取 `PATH` 中的 `agy` |
| `KIBITZ_AGY_CREDENTIAL` | 已登录的 agy 凭据文件；每个用例把它复制进一个全新的 HOME，原文件不会被修改 |
| `KIBITZ_REAL_AGY_DIR` | 存放 HOME、工作区、agy 日志和原始输出的目录，默认是 pytest 的临时目录 |

每个用例只启动一个 `agy -p` 进程；用 `-k` 可以只跑其中一个。agy 已登录时可以先用 `agy usage --json` 确认额度，这个命令不消耗额度。`KIBITZ_REAL_AGY_DIR` 里的 agy 日志含账号邮箱，凭据副本也在其中，不要放进仓库。

真实测试使用 adapter 的默认 settings，只把 agy 固定在 default 模式，用于隔离诊断，不是处理不可信仓库的配置。

## 真实运行环境测试

`tests/test_real_runtime.py` 在本机 Docker 上用构建出的镜像、真实的 agy 和真实的出网检查运行环境，默认跳过。docstring 标了 `quota` 的用例启动 `agy -p`、消耗额度：内置命令执行被拒绝、live 运行能用 `search_web` 而没有子代理、checkout 里的工作区定制（四个定制目录里的 hooks、stdio MCP server、rules、skills、plugins，以及运行中经 Exec 删除、改名、重写这些目录的尝试）都不会被 agy 加载而根目录的 `AGENTS.md`/`GEMINI.md` 仍然生效、lizzieyzy-next #262 的 Replay Classification（判为 `bug`，命令都经 MCP 执行），以及 #262 的 Classification 加续接会话的 Reproduction（两次 `agy -p`，结论 `reproduced`，两步复现核查都通过）；其余用例不调用模型：Harness 镜像的 agy 版本、安装目录权限和自动更新开关，Exec container 读不到凭据且只能访问白名单主机，Maven 经代理解析依赖，Harness container 无法访问任意主机。

```bash
KIBITZ_REAL_RUNTIME=1 \
KIBITZ_RUNTIME_STATE="$HOME/kibitz-runtime" \
KIBITZ_REAL_262_SOURCE="$HOME/lizzieyzy-next-262" \
KIBITZ_REAL_262_ISSUE="$HOME/issue-262.json" \
uv run pytest -s tests/test_real_runtime.py
```

| 变量 | 作用 |
|---|---|
| `KIBITZ_RUNTIME_STATE` | 运行环境的状态目录：凭据存储、会话、共享缓存、运行记录。登录凭据用 `DockerBackend.credentials.install(token, scope)` 复制进来一次，原文件不会被修改 |
| `KIBITZ_REAL_262_SOURCE` | wimi321/lizzieyzy-next 的受限 clone：只含 PR #269 合并提交的第一父提交及其祖先，不配置 remote |
| `KIBITZ_REAL_262_ISSUE` | GitHub REST API 返回的 #262 issue JSON |

状态目录里的运行记录含 agy 日志（有账号邮箱）和凭据，不要放进仓库。

## 本机端到端运行

`kibitzbot.testing.local_e2e` 搭一个合成场景，让 `serve` 用真实的 Phase runner 和真实的 agy 跑完“分类 → 复现 → 核查 → Draft”。GitHub 一侧全部是本地的：clone 池的远端是本地 bare repo，里面是一个带已知 bug 的小程序（`calc.py` 的 `mean` 除以个数减一）；fake GitHub 通过 HTTP 提供描述这个 bug 的 issue 和 shadow 仓库；App 密钥是现场生成的测试密钥对；profile 声明 `linux`、写入阶段 `shadow`，Exec 镜像直接用 `python:3.12-slim`。只有 agy 的模型调用离开本机，一次完整运行是两次 `agy -p`（Classification 和续接会话的 Reproduction），消耗额度。

```bash
DIR="$HOME/kibitz-e2e"     # 空目录，放在仓库之外
uv run python -m kibitzbot.testing.local_e2e prepare "$DIR"
uv run python -m kibitzbot.testing.local_e2e login "$DIR" \
  --token "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" \
  --scope "$HOME/.config/antigravity/credential-user-scope"

# 终端 1：fake GitHub（默认端口 18080）
uv run python -m kibitzbot.testing.local_e2e github "$DIR"

# 终端 2：serve。黑洞代理让任何漏向外网的 GitHub 请求直接失败
HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost \
  uv run kibitz --config "$DIR/kibitz.toml" serve

# 终端 3：排一次分诊，由 serve 执行
uv run kibitz --config "$DIR/kibitz.toml" retry kibitz-e2e/calc#1
uv run kibitz --config "$DIR/kibitz.toml" status
```

- `login` 把 agy 登录复制进 `$DIR/state/runtime` 的凭据存储，原文件不会被修改。
- `retry` 在 `serve` 持有运行锁时只排队，打印任务编号；`serve` 在下一次检查队列时执行（场景配置的 `poll_seconds` 是 5）。
- fake GitHub 把收到的每个请求追加到 `$DIR/github-requests.jsonl`：方法、路径、凭据种类、状态码，写请求还有请求体。Draft 是发往 `kibitz-e2e/kibitzbot-shadow` 的 `POST`，正文含两个阶段的 Verdict 和待执行的写操作。
- 运行记录在 `$DIR/state/runtime/records/<运行 ID>/`：`run.json`（阶段、模式、提交、容器镜像、MCP 握手、命令数、核查结论、用量）、`stdout`（agy 的 stream-json）、`exec.jsonl`（MCP 执行记录）、`agy.log`。SQLite 里每个阶段的运行行指向对应的 `exec.jsonl`。
- 场景的 Docker 资源名以 `kibitze2e` 开头（`prepare --prefix` 可改）；结束后用 `docker volume rm kibitze2e-credentials kibitze2e-sessions` 删掉凭据和会话卷，用 `docker image rm $(docker image ls -q --filter label=org.kibitzbot.prefix=kibitze2e)` 删掉场景构建的镜像。

`$DIR` 里有 agy 日志（含账号邮箱）、凭据副本和测试私钥，不要放进仓库。

## Replay

Replay 在已关闭、并且有已合并修复 PR 的 issue 上重跑分诊：修复前版本（修复 PR 合并提交的第一父提交）跑 Classification，需要复现且 profile 有可执行平台时再跑 Reproduction（含两步复现核查）；需要复现但没有可执行平台时，和 live 一样在静态证据核查通过后得到 `platform_unavailable`。修复后版本（合并提交本身）只跑 Classification，看它能否认出重复或“已修复”。Replay 不写 GitHub，也不产生 Draft；运行不开放 `search_web`。

### 准备

1. 同步 issue 索引：`kibitz index sync <owner/name>`。目标 issue 的标题和正文按它创建时的样子从索引重建；正文在之后被编辑过、又没有编辑历史可还原时，这个样本不运行，在报告里列为排除。
2. 源 clone 来自 clone 池：`replay run` 选样本时和每个 Replay 任务开始时，都先像 live 运行一样把仓库的默认分支 fetch 进 `clone_pool` 下的裸 clone（不存在就新建，remote 由 `clone_remote` 决定）。修复 PR 的合并提交不在默认分支的历史里时，样本被排除并在报告里列出。合并提交和它的第一父内容完全相同时也排除：修复前、修复后两个版本没有差别，测不出 bot 能否认出修复。常见原因是修复先经别的 PR（例如集成 PR）进了默认分支。
3. `[quota]` 要配置好：Replay 受 Quota reserve 约束（R = 0.60），读不到额度时 Replay 任务不会开跑。

### 运行与报告

```bash
kibitz replay run <owner/name> <number> [<number> ...]   # 选样本、入队、运行队列
kibitz replay run <owner/name> <number> … --candidate <目录>  # 用目录里的候选 profile
kibitz replay report [<owner/name>]                      # 指标与每次运行的明细
```

`--candidate` 用一份还没部署的 profile 排任务，样本、任务和结果按候选的身份（profile 和镜像定义的内容摘要）与已部署 profile 的分开，下面“是否重跑”的规则在各自的身份内适用；目录要求和执行方式见[架构](architecture.md#候选-profile-的-replay-任务)。`replay report` 先列已部署 profile 的一节（标题带 `(deployed profile)`），再按候选各列一节，标题写明候选的 profile 摘要和镜像定义摘要（前 12 位），并注明 `not counted toward the stage gate`；候选的一节用它自己的快照计分，下面的指标和样本数都只算它自己的结果。仓库还没有已部署 profile 时只列候选的各节。

`replay run` 为每个 issue 定位修复 PR：先找关闭这个 issue 的 PR（timeline 的 `closed` 事件来自该 PR），再找合并提交等于关闭提交（`closed` 事件的 `commit_id`）的 PR，最后找在侧栏关联的 PR；只被提及（cross-reference）的 PR 不算修复，同一层有多个候选时样本被排除。每个样本入队两个任务（`replay_pre_fix`、`replay_post_fix`）。是否重跑看每个版本在当前提交上的最新结果，也就是报告计分用的那一条：最新结果成功的版本不再重跑，加 `--again` 才会重跑；最新结果是失败（`failed: …`）的版本不加 `--again` 也会重新入队，不论它是从未成功过，还是成功之后用 `--again` 重跑时失败了（这时报告也按这次失败计，样本不算两版本都已评估）。所以恢复失败的批次时直接再执行一次 `replay run` 即可，加 `--again` 会把最新结果成功的版本也重跑一遍。重新选样时修复 PR 变了（比如 issue 被 reopen 后由另一个 PR 修复），两个版本的提交也随之改变：之前在旧提交上的结果不沿用、不计分，只在明细里列出；还在排队的旧任务被作废（`superseded: …`），两个版本按新的提交重新入队。作废的任务从未运行，不算结果：之后又选回原来的修复时，这两个版本照样重新入队，跑完之前不计入两版本都已评估的样本数。任务在 Replay 车道里排队：每取一个 Replay 任务之前，先处理期间到达的 webhook，live 任务总是先跑，正在跑的阶段不会被打断。闸门挡住时，命令打印当时的额度读数和每个池的计算（剩余、预留线、c）。

每个 Replay 任务开始时构造自己的受限 clone：一个裸仓库，只有一个分支 `refs/heads/replay` 指向该版本的提交，没有 remote、标签和 reflog；构造方式是从 clone 池的裸 clone 只取这一个提交，构造后逐个核对对象库里的每个对象都能从这个提交到达，不满足就不运行。它作为 `RunContext.source` 交给 Phase runner，首次运行和第二步重跑的 worktree 都从它克隆；运行记录 `run.json` 的 `source`（重跑另有 `rerun_source`、`rerun_checkout`）记下这一点。`as_of` 是 issue 的创建时间，两个版本相同。任务结束后受限 clone 被删除，核验结果（提交、提交数、分支）留在状态库里，报告会列出。

打分按项目给出：

- **Classification 一致率**：只统计修复前的运行，在标签空间里比较。预测的 Classification 经 profile 的 `label_map` 得到标签，这个标签在 issue 现有的、能由某个 Classification 映射得到的标签里，就算一致；issue 没有这样的标签时不计入，在报告里列出。修复后的版本已经含有修复，正确的输出是 `duplicate` 加上指向修复的 `fixed_in`，所以修复后的 Classification 不计入一致率，只用下面的“已修复”识别率计分；报告照样列出它的 `primary` 和 `fixed_in`。
- **修复前的重复误判数**：样本都有修复，修复前预测为 `duplicate` 的都算误判。
- **修复后的“已修复”识别率**：`fixed_in` 指向以下任一项才算识别成功：该样本的修复 PR（`#N`、`owner/name#N`、PR 链接等）；只属于这个 PR 的提交，即 `git rev-list <merge>^1..<merge>` 范围内的提交，包括合并提交本身、合并提交的第二父和 PR 里的中间提交。提交写完整 SHA 或无歧义前缀都可以（至少 7 位，且长到在源 clone 里只指向这一个对象），合并提交也一样。第一父及更早的提交、有歧义的前缀、不存在的提交都不算。这组提交在选样时从源 clone 算出并随样本保存，所以生成报告不需要访问 clone；在记录这组提交之前选的样本，提交只认完整 SHA，对它再执行一次 `kibitz replay run` 就会重新选样并补上，修复 PR 没变时已经跑完的版本不会重跑。
- **复现被确认的比例**（只作参考）：修复前跑了 Reproduction 的样本中，结论为 `reproduced` 且核查通过的比例。

阶段失败的运行不打分，在明细里列出错误。报告第二行的 `<n> evaluated on both versions` 是两个版本都有结果、且都没有失败的样本数，升档门槛的样本数看这一项。issue 实际标签里有一部分可能是报告者选的 issue 模板自动加的，而不是分诊结论，它们照样计入；报告把 issue 创建后 60 秒内就有的标签标为 `[at filing]`。明细里还有作者（是否仓库所有者）、修复 PR、两个版本的提交和每次阶段运行的运行记录编号。

把项目调到 `shadow` 以上要先满足的样本数、一致率等门槛，见[运维的升档门槛](operations.md#升档门槛)。
