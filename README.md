# kibitzbot

自托管的 GitHub issue 分诊 bot。它以 GitHub App 身份运行，对接入项目的新 issue 做 Classification、在隔离环境里尝试 Reproduction，并对后续评论做 Follow-up。agent 由未修改的 `agy` CLI（Harness）驱动，每个阶段只返回结构化的 Verdict；所有 GitHub 写入都由 kibitzbot 自己执行。

## 状态

v1 已部署在一台 aarch64 Linux 主机上运行。写入阶段分 `shadow`（写操作全部转成 Draft）和 `publish`（直接执行全部写操作）两级。私有的测试仓库在受控测试中直接执行过 👀、标签、评论和以 duplicate 关闭（包括维护者 reopen 之后不再关闭和运行中急停），测完已恢复为 `shadow`；Reporter 回复后由 bot 重新打开 issue 还没有在真实 GitHub 上验收。第一个真实项目 `qiyi71w/readboard` 已达到[升档门槛](docs/operations.md#升档门槛)，仓库中它的 profile 为 `publish`：部署后 bot 在这个仓库直接打标签、发分诊评论，并以 duplicate 关闭判为重复的 issue。

## 快速开始

需要：一台 Linux 主机（带一块单独的数据卷）、一个接收 Draft 的私有 shadow 仓库、一个 agy 账号，以及一个 GitHub 账号或组织，用来注册 kibitzbot 的 GitHub App。

1. 按[安装](docs/install.md)部署：专用用户、数据卷与配额、出网过滤、rootless Docker 与 gVisor、配置和秘密、[注册 GitHub App](docs/install.md#注册-github-app) 并安装到目标仓库和 shadow 仓库、Harness 镜像与 agy 登录、服务单元和 webhook 入口。
2. 接入一个仓库，按[接入一个仓库](docs/profiles.md#接入一个仓库)；Replay 冒烟期间不停服务，启用时重启一次：
   1. 用 `kibitz profile draft <owner/name> --profiles-dir <草稿目录>` 生成 profile 草稿，补全后由 root 装进一个候选目录（布局与 `profiles_dir` 相同，归 root，服务不加载它），`kibitz profile validate --profiles-dir <候选目录>` 全部 `ok`；
   2. Replay 冒烟：在服务的配置上先 `kibitz index sync <owner/name>` 回填 issue 索引，再用 `kibitz replay run … --candidate <候选目录>` 对**至少 5 个已关闭的 issue** 排 Replay，由服务在实时任务之间执行，直到 `kibitz replay report <owner/name>` 里这个候选一节的 `<n> evaluated on both versions` 至少为 5，见 [Replay 冒烟](docs/profiles.md#4-replay-冒烟)。冒烟结果不计入升档门槛；
   3. 冒烟通过后由 root 把 profile 装进服务的 `profiles_dir`，重启服务，profile 以 Shadow mode 启用；冒烟期间被记为 `ignored: no profile` 的投递不会再处理，需要分诊的 issue 用 `kibitz retry` 补，见[启用 Shadow mode](docs/profiles.md#5-启用-shadow-mode)。
3. `kibitz status` 里能看到这个仓库，写入阶段为 `shadow`。
4. 在仓库里新开一个 issue；维护者开的 issue 默认跳过，在 issue 下评论 `@kibitzbot`（App 的 slug）即开始分诊。运行结束后，shadow 仓库里出现 `Draft: <owner/name> issue <n>`，`kibitz drafts` 列出它，目标仓库没有任何写入。

不部署也可以先在本机用合成场景跑通一次，见[本机端到端运行](docs/development.md#本机端到端运行)。

## 文档

- [架构](docs/architecture.md)：事件流、触发策略、运行队列、issue 状态机和写入链路
- [运维](docs/operations.md)：配置、命令、Project profile 的核对、Exec 镜像的首次构建、写入阶段、升档门槛与急停开关、Shadow mode 与 Draft 评审
- [安装](docs/install.md)：在一台 Linux 主机上部署：专用用户、出网过滤、rootless Docker 与 gVisor、服务单元、webhook 入口和隔离检查
- [Project profile 与接入指南](docs/profiles.md)：profile 格式与核对、`profile draft` / `profile validate`、接入新仓库的步骤、已接入的仓库
- [开发与测试](docs/development.md)：环境准备、fixture 测试、真实 Harness 测试、各种 fake 的用法
- [术语表](GLOSSARY.md)
- [设计决策（ADR）](docs/adr/)

## 许可

[MIT](LICENSE)。`src/kibitzbot/prompts/` 中改写自 robomp 的提示词沿用其 MIT 许可，许可文本与署名见 [ROBOMP-LICENSE](src/kibitzbot/prompts/ROBOMP-LICENSE)。
