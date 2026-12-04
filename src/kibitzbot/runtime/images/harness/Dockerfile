# Harness container: the unmodified agy CLI at a pinned version, installed read-only.
#
# URL and SHA-512 per architecture are the versioned release entries of agy's updater
# manifests (<updater>/manifests/linux_<arch>.json). The build fails when the payload does
# not match. The install directory is root-owned and 0555, the container runs as uid 10001
# on a read-only root filesystem, and AGY_CLI_DISABLE_AUTO_UPDATE=true (agy accepts only
# that exact string) keeps the auto-updater from even trying.
FROM ubuntu:26.04

ARG TARGETARCH
ARG AGY_VERSION=1.5.23
ARG AGY_URL_AMD64=https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.23-4790387785728000/linux-x64/cli_linux_x64.tar.gz
ARG AGY_SHA512_AMD64=cc4e39f1b45ea810ffebb0616d0d411202462429078fc95bd70ca944f6d9845c55b07c2a768107b19460aa8b7cdd83ec6894d050d43eba56dcee36414ca88397
ARG AGY_URL_ARM64=https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.23-4790387785728000/linux-arm/cli_linux_arm64.tar.gz
ARG AGY_SHA512_ARM64=88cae256113f33260a6bff218c23e69724f07d2e62a50637b0195b5082abd73e7d2189fde58ed7ee8d6014b1720e71feab529f9a3579ddc26834c3c9eeeaa4e3

RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
      amd64) url="$AGY_URL_AMD64"; sha="$AGY_SHA512_AMD64" ;; \
      arm64) url="$AGY_URL_ARM64"; sha="$AGY_SHA512_ARM64" ;; \
      *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    curl -fsSL -o /tmp/agy.tgz "$url"; \
    echo "$sha  /tmp/agy.tgz" | sha512sum -c -; \
    mkdir -p /opt/agy/bin; \
    tar -xzf /tmp/agy.tgz -C /opt/agy/bin antigravity; \
    mv /opt/agy/bin/antigravity /opt/agy/bin/agy; \
    chown -R root:root /opt/agy; \
    chmod 0555 /opt/agy/bin/agy /opt/agy/bin /opt/agy; \
    rm /tmp/agy.tgz; \
    apt-get purge -y curl; \
    apt-get autoremove -y; \
    rm -rf /var/lib/apt/lists/*; \
    useradd --uid 10001 --create-home --home-dir /home/agy --shell /usr/sbin/nologin agy; \
    install -d -o 10001 -g 10001 /work

LABEL org.kibitzbot.agy-version="${AGY_VERSION}"
ENV PATH=/opt/agy/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/home/agy \
    LANG=C.UTF-8 \
    AGY_CLI_DISABLE_AUTO_UPDATE=true \
    AGY_PINNED_VERSION=${AGY_VERSION}
USER 10001
WORKDIR /work
ENTRYPOINT ["agy"]
