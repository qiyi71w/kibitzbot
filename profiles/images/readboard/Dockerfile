# Exec image for qiyi71w/readboard: static analysis only (shell, git, ripgrep, Python).
#
# readboard is a Windows desktop program (.NET 10 WinForms/WPF with WebView2). v1 has no
# Windows executor, so this image serves Classification only and never runs a build: when
# an issue needs reproduction the run reports that the platform is unavailable. No egress
# (no egress.txt). Runs as uid 10001 on a read-only root filesystem; every base image and
# package here exists for linux/amd64 and linux/arm64.
FROM debian:trixie-slim

RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      bash ca-certificates coreutils git python3 ripgrep; \
    rm -rf /var/lib/apt/lists/*; \
    useradd --uid 10001 --no-create-home --home-dir /tmp --shell /bin/bash exec

ENV LANG=C.UTF-8
USER 10001
WORKDIR /work
CMD ["bash"]
