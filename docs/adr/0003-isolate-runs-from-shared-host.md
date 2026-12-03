# 运行环境与共享宿主隔离

部署主机同时运行其他生产服务，而 Harness 会在不可信 issue 内容的驱动下执行任意命令。因此运行环境由一个不属于 sudo、docker 等特权组的专用用户以 rootless 容器运行，容器使用 gVisor，出网按该用户 uid 只放行白名单代理，并封锁云元数据、私网和 VPN 网段；Orchestrator 与 GitHub App 私钥归属另一个专用用户。宿主现有的 rootful Docker 不用于 bot。

## Consequences

- 命令执行与 Harness 的模型凭据分属两个容器，见 ADR-0006。
- 主机没有 KVM，无法使用微虚拟机；gVisor 是可用的最强隔离，构建会因此变慢。
