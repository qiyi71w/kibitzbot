# 运行中的 agy 不加载 checkout 里的工作区定制

agy 1.5.23 会从工作区根目录的 `.agents/`、`.agent/`、`_agents/`、`_agent/` 加载工作区定制：rules、skills、agents、hooks（`hooks.json`）、MCP server（`mcp_config.json`）和 plugins。hooks 和 stdio 型 MCP server 由 agy 在 Harness container 里自己启动，而 Harness container 持有模型凭据。在这几个目录里放好 canary 实测，headless（`-p`）运行时四个目录里的 hooks、stdio MCP server 和 plugins 全都执行了，plugin 自带的 rules 也进了模型上下文，没有工作区信任之类的闸门。这几个目录可能来自目标仓库的内容，也可能在运行中由 Exec container 或 Harness 的文件写入工具写出来。只拦住 agent 能调用的工具，拦不住这条路。

因此 checkout 只允许根目录的 `AGENTS.md` 和 `GEMINI.md` 原样生效，这四个目录在 Harness 和 Exec 两个容器里都挂一个只读的空 tmpfs。宿主在每次起容器之前，先把这四个路径整理成空的真实目录：符号链接、普通文件和带内容的目录一律删除，删除时不跟随链接，也不读取内容。这一步做完之前，本次运行的容器都还没启动。

## Considered Options

- 只在 Harness container 里覆盖：仓库自带的定制可以挡住，运行中写入的挡不住。如果 Exec container 删掉或改名宿主上的挂载点目录，内核会把 Harness 那边的挂载摘掉，再写进去的内容 agy 就能看到。Exec container 里也挂上之后，这几个路径成了它自己 mount namespace 的挂载点，`rmdir`、`rename` 返回 `EBUSY`，往里写返回 `EROFS`。
- 只在 checkout 之后删除这几个目录：运行中写入的仍然挡不住。
- 在 `settings.json` 里关掉工作区定制：agy 二进制里有工作区信任和插件开关的字样，但没有可靠的文档化开关；headless 运行时也没有看到信任闸门生效。

## Consequences

- Exec container 也看不到目标仓库里这四个目录的内容。名为 `_agent` 的源码目录在复现里不可用，构建涉及这些目录时会失败。
- 挂载目标在起容器前已经是真实目录，Docker 不会顺着仓库里的符号链接，把 tmpfs 挂到容器里别的路径上（例如 Harness 的 HOME）。
- Replay 重跑用的补丁不包含这四个目录。
- 主机隔离检查（N1）里 Exec 的挂载预期包括 `/work`、`/cache`，以及这四个只读的空挂载点。
- agy 升级可能新增定制目录或改变加载规则，升级时要重跑带 canary 的真实探针。
