FROM factoriotools/factorio:2.0.77 AS base

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 845 -g 845 /factorio

FROM node:22-bookworm-slim AS companion
WORKDIR /companion
ADD --checksum=sha256:d4c4c5d00985e2017a66d8f94e7f1b4d672c315b437ce22c533a28966c269efb https://codeload.github.com/qwert21ant/factorio-codex/tar.gz/a81a166bc74098ff0810cf6ed5c49aba500c6c62 /tmp/companion.tar.gz
RUN tar -xzf /tmp/companion.tar.gz --strip-components=1 \
    && npm ci --no-audit --no-fund && npm run build && npm prune --omit=dev

FROM base AS agent-mod
WORKDIR /package
COPY --from=companion /companion/mod/agentic-companion agentic-companion_0.41.0
COPY --from=companion /companion/LICENSE /companion/NOTICE.md agentic-companion_0.41.0/
RUN python3 -m zipfile -c /agentic-companion_0.41.0.zip agentic-companion_0.41.0

FROM base
WORKDIR /app
COPY --from=companion /usr/local/bin/node /usr/local/bin/node
COPY --from=companion /companion/node_modules /companion/node_modules
COPY --from=companion /companion/companion/dist /companion/companion/dist
COPY --from=companion /companion/companion/package.json /companion/companion/package.json
COPY --from=agent-mod /agentic-companion_0.41.0.zip .
COPY panel.py .
COPY static/ static/
USER 845:845
ENTRYPOINT ["python3", "-u", "/app/panel.py"]
