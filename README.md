# kibitzbot

自托管的 GitHub issue 分诊 bot。它以 GitHub App 身份运行，对接入项目的新 issue 做 Classification、在隔离环境里尝试 Reproduction，并对后续评论做 Follow-up。agent 由未修改的 `agy` CLI（Harness）驱动，每个阶段只返回结构化的 Verdict；所有 GitHub 写入都由 kibitzbot 自己执行。

## 状态

开发中，尚未部署到生产环境。服务主链路已经实现：webhook 接收、触发策略、运行队列、issue 状态机、评论渲染、按写入阶段执行或转成 Draft 的 GitHub 写入，以及 agy 的 Harness adapter。真实的运行环境（本机 Docker 上的 Harness 和 Exec container，驱动真实的 agy）已经能在本机跑通“分类 → 复现 → 核查 → Draft”，首次运行的步骤见[本机端到端运行](docs/development.md#本机端到端运行)。所有项目目前都停在 Shadow mode。

## 文档

- [架构](docs/architecture.md)：事件流、触发策略、运行队列、issue 状态机和写入链路
- [运维](docs/operations.md)：配置、命令、Project profile 的核对、写入阶段与急停开关、Shadow mode 与 Draft 评审
- [安装](docs/install.md)：在一台 Linux 主机上部署：专用用户、出网过滤、rootless Docker 与 gVisor、服务单元、webhook 入口和隔离检查
- [Project profile 与接入指南](docs/profiles.md)：profile 格式与核对、`profile draft` / `profile validate`、接入新仓库的步骤、已接入的仓库
- [开发与测试](docs/development.md)：环境准备、fixture 测试、真实 Harness 测试、各种 fake 的用法
- [术语表](GLOSSARY.md)
- [设计决策（ADR）](docs/adr/)

## 许可

[MIT](LICENSE)。`src/kibitzbot/prompts/` 中改写自 robomp 的提示词沿用其 MIT 许可，许可文本与署名见 [ROBOMP-LICENSE](src/kibitzbot/prompts/ROBOMP-LICENSE)。
