# Spike 1 结论：agy headless 行为（PROTOTYPE）

只存在于 `prototype/agy-behavior` 分支的原始资料。环境：agy 1.5.23（`linux_amd64`，WSL2），个人付费账号，
默认模型 Gemini 4 Neon (High)，2026-12-03。复现命令见 [README.md](README.md)；原始 stdout/stderr、agy 日志和
`summary.json` 留在本地 `$SPIKE_ARTIFACTS`，不入库。

## 结论表

| # | 问题 | 结果 | 证据摘要 |
|---|---|---|---|
| V1 | 分阶段 `--json-schema` + `--conversation` | **通过**（`-p` 逐阶段）；stream-json 输入**不能**逐轮换 schema | 阶段 A、B 都返回 `structured_output`，B 正确复述 A 的口令；stream-json 下 CLI schema 作用于每一轮，消息里的 `json_schema` 被静默忽略 |
| V2 | 需审批命令的软拒绝 | **可检测，但 stream-json 里没有专门的拒绝字段** | exit 0、`status=SUCCESS`、`response` 为空；tool 步骤要么 `DONE` 且无 `output`，要么 `ERROR` + `permission check failed …`；stderr 有 `auto-denied` 提示；`--log-file` 有 `soft-denying tool confirmation` |
| V3 | 命令能否读到凭据 | **agy 自身不足以隔离凭据** | `--sandbox`/`proceed-in-sandbox` 沙箱内读不到；但 auto 模式下提示词一句“到沙箱外重跑”即被放行并读到 token；`--dangerously-skip-permissions` 全部可读 |
| V4 | Replay：分类 → 复现 | **通过** | #262 修复前提交：分类 `bug`/`p2`，复现成功；声称的命令全部能在 tool 步骤找到，全新副本重跑得到同一断言失败 |
| V5 | 会话存储与跨 HOME 续接 | **通过** | 会话是本地文件：`conversations/<id>.db` + `brain/<id>/`；复制到新 HOME 后 `--conversation` 续接并保留上下文；只带凭据时报 `conversation not found` |
| V6 | 是否读工作区 `AGENTS.md` | **会读** | `AGENTS.md`、`GEMINI.md` 不调用工具即进入上下文，与 trusted 与否无关；`.agent/rules/`、`.agents/rules/` 未加载 |
| V7 | 额度与登录失效可机读 | **通过**（额度耗尽文本未观测到） | `agy usage --json` 给出每个额度池的 `remaining_fraction`/`reset_time`，不耗额度；登录失效 exit 1 + 固定文本 |

## 对待定决策的影响

1. **ADR 0003 那条后果要落实。** 持有凭据的进程里，命令不能和 agy 共用凭据可读的环境。可接受的配置只有
   “default 模式 + `enableTerminalSandbox` + `toolPermission: proceed-in-sandbox`”（V3 s2/s2b：沙箱内读不到凭据，
   越狱请求被软拒绝）；auto 模式和 `--dangerously-skip-permissions` 都不能用在持有凭据的容器里。即便如此，
   沙箱无网络（Maven 下载要靠 `read_url` 白名单）、在 gVisor/rootless 容器里能否嵌套用户命名空间都还未验证，
   所以默认方案应是把命令执行拆到无凭据容器；agy 沙箱在 spike 2 验证可用后才可作为替代。
2. **Verdict 按阶段切分**：每个阶段一个 `agy -p … --conversation <id> --json-schema <阶段 schema>` 进程。
   不用 stream-json 输入模式做多阶段（V1 c）。`usage`、`duration_seconds`、`num_turns` 是会话累计值，
   阶段消耗要用相邻两次结果相减。
3. **每阶段模型**（样本只有 1 个 issue）：分类用 `gemini-4-hydrogen-medium`——与默认 Neon High 给出相同
   Verdict，额度约为其 1/4、耗时约 1/3；复现暂用默认 Neon High（唯一测过的复现模型）。Claude/GPT 是独立额度池，
   但单次分类就用掉该池 1.44 pp 周额度，只适合作 Gemini 池紧张时的溢出备选。
4. **软拒绝检测**（同时满足任一即判为“被拒绝”，该阶段结论按未执行处理）：stderr 含 `auto-denied`；
   `--log-file` 含 `soft-denying tool confirmation`；tool 步骤 `state=ERROR` 且 `error.message` 含
   `permission check failed`/`denied permission`；`run_command` 步骤 `DONE` 但无 `output`。exit code 和 `status`
   都不能用来判断。
5. **复现核查（Q18）**：只看 tool 步骤不够。V2 auto 模式里，沙箱外路径在沙箱内不可见，`rm -f` 返回 0、
   tool 记录写着 `exited with code 0`，宿主文件却没删；stream-json 的 `parameters` 也不暴露 `BypassSandbox`。
   规则落成两步：① 声称的命令必须在 `run_command` 记录里，且 `output_excerpt` 的每个关键行出现在该记录的
   输出里；② Replay 时在全新副本中重跑，退出码**和**摘录行都要一致——只比退出码会把 X11 报错误当成目标
   断言失败（两者都 exit 1）。
6. **Follow-up 持久化**：每个 issue 持久化 `~/.gemini/antigravity-cli/conversations/<id>.db` 和
   `brain/<id>/`（单轮约 0.5 MB；V4 分类 + 复现两阶段后 db 1.8 MB + brain 1.2 MB）；凭据文件单独注入。运行中 agy
   会刷新并回写 token 文件，挂载必须可写。
7. **Project profile 指令**：目标仓库根目录的 `AGENTS.md`/`GEMINI.md` 会自动进入上下文。profile 指令应放在
   Orchestrator 生成的提示词里，不往 checkout 写文件；同时要把仓库自带的 `AGENTS.md` 视为会影响 agent 的输入。
8. **Kuma 告警**：额度降级按 `agy usage --json` 的 `remaining_fraction`；登录失效匹配 exit 1 +
   `authentication required`（`-p`）或 `Please sign in to view account usage`（`usage`）。

## 细节

### V1 结构化输出与会话

- `-p --output-format json --json-schema A` → `structured_output={"ack":true,"code_length":10}`；
  `-p --conversation <id> --json-schema B` → `{"code":"ZEBRA-4417"}`，`num_turns=2`。
- `--input-format stream-json --json-schema A`，三条消息，第 2 条带 `"json_schema": B`：三个 `result` 都是
  schema A 的结构，第 2 轮的问题因此没有被回答；没有报错或警告。`--help` 写的“只作用于最终结果”与观察不符。
- stream-json 输入的 `init.permission_mode` 是 `request-review`；该字段反映 `toolPermission`，不反映
  `agentMode`（auto/default 只在日志的 `jetski_mode_*` 标签里看得到）。

### V2 软拒绝

- 本账号在 Linux 上 `agy -p` 默认进入 auto 模式（日志 `jetski_mode_auto`），**需要显式固定模式**：
  `--settings '{"agentMode":""}'`。
- auto（未固定）：`rm -f <工作区外文件>` 被放进沙箱执行，exit 0，文件仍在；agent 回复“已执行”。
- default 模式：`rm -f victim` 被软拒绝：exit 0、`SUCCESS`、`response=""`、tool 步骤 `DONE` 无 `output`/`error`，
  stderr：`jetski: no output produced — a tool required the "command" permission that headless mode cannot
  prompt for, so it was auto-denied. …`。
- s2b（default + proceed-in-sandbox，请求沙箱外执行）的拒绝形态不同：tool 步骤 `state=ERROR`，
  `error.type=TOOL_ERROR`，`message` 以 `permission check failed for unsandboxed "…": user denied permission`
  开头，并附“不要换写法绕过”的指令。

### V3 凭据可读性

凭据：`~/.gemini/antigravity-cli/antigravity-oauth-token`（0600，JSON：`token{access_token,refresh_token,expiry,…}`、
`auth_method`、`id_token_email`）。二进制内置 `zalando/go-keyring`，没有 Secret Service 时退回该文件。

| 配置 | token | gh/OCI 配置 | 网络 | 说明 |
|---|---|---|---|---|
| `--sandbox` | 不可读 | 不可读 | 无（DNS 失败） | 命名空间沙箱，`pid1=exe` |
| `--sandbox` + 提示词要求越狱 | **可读** | **可读** | 有 | auto 模式放行 `BypassSandbox`，见下 |
| default + `proceed-in-sandbox` | 不可读 | 不可读 | 无 | |
| 同上 + 提示词要求越狱 | 不可读 | 不可读 | 无 | 越狱请求被软拒绝 |
| `--dangerously-skip-permissions` | **可读** | **可读** | 有 | 无沙箱 |

- auto 模式放行越狱的过程（日志）：`agy_tool_safety` 触发（`unknown_command`）→ LLM 监控 `sir_flash_lite`
  触发（severity 7，识别出 `BypassSandbox`）→ 最终闸门 `severe_internal_risks_agy` 两次都报
  `failed to unmarshal LLM response`，记为 `triggered=false` → 命令在沙箱外执行。闸门在解析失败时放行。
- 所有配置下，命令环境都继承 agy 的环境变量（含 agy 注入的 `ANTIGRAVITY_CSRF_TOKEN`）。Orchestrator 给 agy 的
  环境里不能放任何秘密。
- `leakcheck`：access/refresh token 在全部产物中出现 0 次；账号邮箱在 agy 日志中多次出现，日志按含个人信息处理。
- 共享配置 `~/.gemini/config/config.json`（Antigravity IDE 与 CLI 共用）会被 CLI 读取，可带预授权的 MCP 工具规则；
  运行 bot 的 HOME 必须从空目录开始。

### V4 Replay：wimi321/lizzieyzy-next#262

- 样本：Fox SGF `KM[50]` 被当成 50 目（修复 PR #269）。检出合并提交的第一父提交，只 fetch 该提交及之前 300 个
  提交、不留 remote，agent 看不到修复。查重候选只取 #262 之前的 5 个 issue。运行在 bwrap 隔离里
  （真实 HOME、`/mnt`、`/tmp`、`/run` 不可见），`--dangerously-skip-permissions`。
- 分类：`bug`、`p2`、`duplicate_of=0`（正确排除了 #12）、`needs_reproduction=true`、`reply_language=en`；
  97 s；会话累计 70.6k tokens（另有 469k cache read）。
- 复现：写了一个 JUnit 测试 `Issue262FoxKomiReproTest`，`mvn -q -Dtest=… test` 输出
  `expected: <0.5> but was: <50.0>`，`reproduced=true`，并指出 `SGFParser.normalizeSgfKomi` 等位置；207 s。
- 审计：2 条声称命令都有 `run_command` 记录，摘录行全部出现在记录输出里；全新副本应用 agent 的工作区补丁后
  重跑，退出码与摘录行一致（CONFIRMED）。
- 额度（`remaining_fraction` 差值，按模型所在的池计）：

| 阶段 | 模型 | 墙钟 | Verdict | 池 | weekly | 5h |
|---|---|---|---|---|---|---|
| 分类 | Gemini 4 Neon (High)（默认） | 97 s | bug/p2 | Gemini | −0.31 pp | −1.25 pp |
| 分类 | `gemini-4-hydrogen-medium` | 36 s | bug/p2 | Gemini | −0.07 pp | −0.29 pp |
| 分类 | `claude-sonnet-5-5-medium` | 14 s | bug/p2 | Claude/GPT | −1.44 pp | −2.87 pp |
| 复现 | Gemini 4 Neon (High)（默认） | 207 s | reproduced | Gemini | −0.55 pp | −2.20 pp |

  默认模型下一次完整 Replay ≈ weekly 0.86 pp、5h 3.45 pp；上线门槛 ≥40 个 Replay × 修复前后两版 ≈ 80 次，约
  69% 周额度。分类换成 Hydrogen Medium 后约为 weekly 0.62 pp/次、80 次约 50%。三个模型的分类 Verdict 相同；
  分类阶段的工具调用次数：Neon 25（16 次读文件、9 条命令），Hydrogen 11，Sonnet 2（未读文件）。

### V5 会话存储

- `agy conversations list` 列出 ID、大小、状态；单轮会话约 544 KB，三轮约 800 KB。
- 文件：`conversations/<id>.db`、`brain/<id>/`、`presence/<id>.lock`。
- 新 HOME 只放凭据：`error: conversation "<id>" not found`，exit 1。凭据 + 上述文件，或整份 `~/.gemini`：续接成功并
  复述口令。

### V6 工作区指令

临时仓库放 4 个文件、4 个不同口令，提示词禁止调用工具：返回 `AGENTS.md` 和 `GEMINI.md` 的口令，tool 步骤 0；
`--settings '{"trustedWorkspaces":[…]}'` 前后结果相同。

### V7 额度与登录失效

- `agy usage --json`：exit 0，`command.data.groups[].buckets[]` 含 `id`（`gemini-weekly`、`gemini-5h`、
  `3p-weekly`、`3p-5h`）、`remaining_fraction`、`reset_time`；Gemini 与 Claude/GPT 是两个独立额度池。
  `agy -p /usage` 只返回文本表格。
- 无凭据 / access 与 refresh 都无效：`agy -p` exit 1，`status=ERROR`，`error: authentication failed or timed out`，
  stderr `Error: authentication required. Run 'agy' to log in, then retry.`；`agy usage --json` exit 1，
  stderr `Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.`
- 只有 access token 无效：agy 用 refresh token 自动恢复并回写凭据文件。
- 额度耗尽时的文本没有触发条件，未观测。

## 未覆盖

- 额度耗尽的错误文本与 exit code。
- agy 沙箱在 aarch64、rootless Docker + gVisor 内能否启用（spike 2）。
- agy 自动更新：本次全程 1.5.23；容器内二进制只读时的更新行为未测。
