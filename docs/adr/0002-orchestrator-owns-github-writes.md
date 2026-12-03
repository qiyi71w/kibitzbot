# GitHub 写入只由 Orchestrator 执行

Harness 每个阶段只返回一份符合 JSON Schema 的 Verdict，不持有 GitHub 凭据，也没有 GitHub 写工具；打标签、评论、关闭等写操作全部由 Orchestrator 根据 Verdict 执行。这样凭据不进入处理不可信输入的环境，Shadow mode 和写入前校验只有一个拦截点，更换 Harness 也只要求它能输出结构化结果。代价是 agent 不能在运行中途自行发言：需要中途反馈时拆成多个阶段，用会话续接串联。

## Considered Options

- 通过 MCP 向 Harness 暴露受限的 GitHub 写工具（robomp 的 host tools 模式）：agent 可以随时评论，但写入逻辑分散到每种 Harness 的工具接入里，凭据也要对运行环境可达。
