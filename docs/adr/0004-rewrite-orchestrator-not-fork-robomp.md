# 重写 Orchestrator，不 fork robomp

robomp（oh-my-pi 仓库内的自托管 issue 分诊 bot）是最接近的参考实现，但它与 omp 绑定的部分——RPC worker、host tools 与 bun 检查门禁、natives 缓存、pi 基础镜像——正是 ADR-0002 的 Verdict 模式用不上的，而且它嵌在 oh-my-pi 的 monorepo 中，测试依赖 omp 的 RPC 客户端。因此 kibitzbot 独立实现 Orchestrator，只借用 robomp 的提示词内容和状态机设计，并按其 MIT 许可保留署名。
