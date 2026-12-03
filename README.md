# kibitzbot

自托管的 GitHub issue 分诊 bot。它以 GitHub App 身份运行，对接入项目的新 issue 做 Classification、在隔离环境里尝试 Reproduction，并对后续评论做 Follow-up。agent 由未修改的 `agy` CLI（Harness）驱动，每个阶段只返回结构化的 Verdict；所有 GitHub 写入都由 kibitzbot 自己执行。

## 状态

开发中，尚无可部署的版本。目前已有项目骨架、模块之间的契约和 agy 的 Harness adapter；运行环境、GitHub 写入和服务本身还在实现。

## 文档

- [开发与测试](docs/development.md)：环境准备、fixture 测试、真实 Harness 测试、两种 fake 的用法
- [术语表](GLOSSARY.md)
- [设计决策（ADR）](docs/adr/)

## 许可

[MIT](LICENSE)。`src/kibitzbot/prompts/` 中改写自 robomp 的提示词沿用其 MIT 许可，许可文本与署名见 [ROBOMP-LICENSE](src/kibitzbot/prompts/ROBOMP-LICENSE)。
