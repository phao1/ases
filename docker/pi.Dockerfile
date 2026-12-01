# Pi execution sandbox for ASES (equivalent to sca-sandbox-pi:latest; multi-arch: amd64 / arm64).
#   docker build -f docker/pi.Dockerfile -t ases-pi:1.5.2 .
#   export ASES_PI_IMAGE=ases-pi:1.5.2
FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm
ARG PI_VERSION=1.5.2
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl ripgrep \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && npm install --global --omit=dev --no-audit --no-fund @earendil-works/pi-coding-agent@${PI_VERSION} \
 && npm cache clean --force
ENV HOME=/agent_home
WORKDIR /workspace
CMD ["sleep", "infinity"]
