"""Run environment of the real Phase runner (ADR 0003, ADR 0006).

- ``phase_runner``: ``ContainerPhaseRunner``, the ``PhaseRunner`` that runs a phase end to
  end, and the per-phase plans (prompt, evidence audit);
- ``environment``: Harness and Exec containers, networks, egress proxies, persistent
  stores (``DockerBackend``, ``RuntimeConfig``);
- ``mcp`` and ``execution``: the run's MCP server and its command tool with the
  authoritative execution record;
- ``settings``: generated agy settings, MCP configuration and main agent;
- ``images``, ``cleanup``, ``worktree``, ``audit``, ``docker``, ``launch``: supporting parts.
"""
