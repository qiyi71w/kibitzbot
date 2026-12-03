# Antigravity 只通过未修改的 agy CLI 接入

Antigravity 附加条款第 6 条禁止在第三方软件中使用 Antigravity 提供的凭据（如 OAuth token），也禁止把 harness 改作外部 agent 循环的裸模型代理；允许以 headless 模式运行未修改的 Antigravity CLI，或通过 ACP、作为其他 harness 的工具或子代理调用。因此使用 Antigravity 额度时，kibitzbot 直接以 `agy` 作为 Harness 运行，不经任何代理把 Antigravity 凭据转接给其他 harness 或模型客户端。

## Considered Options

- 经 OpenAI 兼容代理（如 CLIProxyAPI）转接 Antigravity 凭据，再由其他 harness 驱动：违反第 6 条，已有自建服务器以这种方式运行而被停用 Antigravity 访问的案例。
