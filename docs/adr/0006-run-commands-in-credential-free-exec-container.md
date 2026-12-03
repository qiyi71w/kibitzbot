# 命令在不含凭据的 Exec container 中执行

原型验证（`prototype/agy-behavior` 分支）表明 Harness 自带的安全层保护不了它自己的凭据：auto 模式下，提示词要求“到沙箱外重跑”即可让命令读到 OAuth token，最终安全闸门在解析失败时放行；跳过审批时所有文件都可读；唯一读不到凭据的配置（default 模式 + 终端沙箱）没有网络。因此每次运行拆成两个容器：Harness container 持有模型凭据，出网只到 Harness 自身用到的 API 主机，并用权限拒绝规则禁用 Harness 自带的命令执行和网页抓取工具、禁止读取凭据目录；Exec container 挂载同一份 worktree，不含任何凭据，运行在 gVisor 中，出网只经包仓库代理的白名单。agent 通过 kibitzbot 提供的 MCP 执行工具在 Exec container 中运行命令，命令与输出由该工具记录，作为 Reproduction 的核查依据。

## Considered Options

- 在 Harness container 内使用 Harness 的终端沙箱（default 模式 + 沙箱内执行）：沙箱没有网络，能否嵌套在 gVisor 与 rootless 容器中未验证，而且同一安全层已出现过失败时放行的情况。

## Consequences

- Harness 仍能用文件读取工具接触自己的凭据：除权限拒绝规则外，Orchestrator 发出任何文本前扫描 token 特征。
