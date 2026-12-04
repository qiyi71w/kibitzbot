# Network helpers of a run: the egress allowlist proxy and the MCP relay. Standard library
# Python only; both run as uid 10001 on a read-only root filesystem.
FROM python:3.12-slim
COPY proxy.py relay.py /app/
USER 10001
ENTRYPOINT ["python3", "-u"]
