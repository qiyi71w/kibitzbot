# Exec image for wimi321/lizzieyzy-next: Java 21, Maven, Xvfb and CJK fonts.
#
# Runs as uid 10001 on a read-only root filesystem. Maven resolves through the run's
# egress proxy (settings.xml) into the shared cache mounted at /cache. Every base image
# and package here exists for linux/amd64 and linux/arm64.
FROM maven:3.9-eclipse-temurin-21-noble

RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      bash coreutils fonts-noto-cjk git python3 xauth xvfb; \
    rm -rf /var/lib/apt/lists/*; \
    useradd --uid 10001 --no-create-home --home-dir /tmp --shell /bin/bash exec

COPY settings.xml /usr/share/maven/conf/settings.xml

ENV MAVEN_CONFIG= \
    LANG=C.UTF-8
USER 10001
WORKDIR /work
# The base image's entrypoint prepares a writable ~/.m2; this image uses /cache instead.
ENTRYPOINT []
CMD ["bash"]
