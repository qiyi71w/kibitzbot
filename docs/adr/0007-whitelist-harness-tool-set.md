# 用工具白名单限定 Harness 的工具集，web search 只在 live 运行开放

agy 的权限规则只认命令执行、文件读写、URL 和 MCP 几类动作：`command(*)`、`read_url(*)` 这类 deny 规则能挡住内置命令执行和网页抓取，但 web search（`search_web`）和子代理没有对应的规则，写进 deny 会被 agy 丢弃。子代理在父进程的 stream-json 里只留下开始和结束两步，它内部的工具调用和拒绝都看不到，Soft denial 判定因此失效；web search 在服务端执行，查询内容会发给搜索服务，返回结果是不可信输入。因此每次运行在新建的 HOME 里生成一个自定义主 agent，用它的 `tools` 白名单作为 Harness 的全部内置工具：`finish`（交付 `--json-schema` 的结果）、`read_file`、`write_file`、`edit_file`，加上 `inheritMcp: true` 继承 kibitzbot 的 MCP 工具，命令只经 MCP 执行工具在 Exec container 里执行；settings 的 deny 规则保留，作为第二层。live 运行（包括 Shadow mode）的白名单另加 `search_web`，Replay 运行不加。

Replay 不开放 web search 的主要原因是时间截断。Replay 用历史 issue 的真实结局给 Verdict 打分，issue 索引和 restricted clone 都把 agent 能看到的内容限制在截断时间点之前；而 web search 查的是今天的网络，可能直接搜到这个 issue 在截断之后的修复提交、发布说明或讨论结局。agent 一旦看到这些，得分衡量的就是检索能力而不是分诊能力，Replay 的分数失真。live 运行面对的是刚提交的 issue，没有“未来”可以泄露，所以保留 web search。

## Considered Options

- 只靠 deny 规则，接受 web search 和子代理：子代理里的拒绝和命令绕过父流的检查，复现核查和 Soft denial 判定都不再可靠。
- 不收窄工具集，只做检测（出现子代理或 web search 步骤就作废该阶段）：模型照常可以调用这些工具，作废只能事后发生，额度照样消耗。
- web search 在所有运行中关闭：live 分诊失去查询外部资料（依赖库行为、上游已知问题）的能力，而 live 的结果另有 Shadow mode 的人工评审把关。

## Consequences

- 兜底检测仍然保留：任何运行出现子代理步骤，或者 Replay 运行出现 `search_web` 步骤，该阶段按 `soft_denied` 作废。live 运行的 `search_web` 查询记入运行记录，方便日后核对。
- Replay 的分数衡量的是不带 web search 的配置；带 web search 的 live 配置靠 Shadow mode 下的 Draft 评审来评估。
- agent 名称每次运行都不同。仓库不能用同名 agent 替换它：checkout 里的工作区定制目录（含 `.agents/agents/`）对 agy 不可见，见 [ADR 0008](0008-hide-workspace-customizations-from-agy.md)。
- 白名单收窄了 agy 的默认工具集（没有目录列举和搜索工具，这些操作改经 MCP 执行工具完成），Verdict 质量要用 Replay 重新评估。
- agy 升级可能改变工具名称或白名单的语义，升级时要重新验证这套配置。
