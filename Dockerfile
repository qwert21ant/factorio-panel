FROM factoriotools/factorio:2.0.77 AS base

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 845 -g 845 /factorio

FROM node:22-bookworm-slim AS companion
WORKDIR /companion
ADD --checksum=sha256:0bdb102c9172848caf278d4199033c19707dc9bd50d00edee5fa79504178eb05 https://codeload.github.com/qwert21ant/factorio-codex/tar.gz/010fcd0ba532af115b3ce61f31b9cb9043378c2b /tmp/companion.tar.gz
RUN tar -xzf /tmp/companion.tar.gz --strip-components=1 \
    && npm ci --no-audit --no-fund && npm run build && npm prune --omit=dev

FROM base AS agent-mod
WORKDIR /package
COPY --from=companion /companion/mod/agentic-companion agentic-companion_0.43.0
COPY --from=companion /companion/LICENSE /companion/NOTICE.md agentic-companion_0.43.0/
RUN python3 -m zipfile -c /agentic-companion_0.43.0.zip agentic-companion_0.43.0

FROM base
WORKDIR /app
COPY --from=companion /usr/local/bin/node /usr/local/bin/node
COPY --from=companion /companion/node_modules /companion/node_modules
COPY --from=companion /companion/companion/dist /companion/companion/dist
COPY --from=companion /companion/companion/package.json /companion/companion/package.json
COPY --from=agent-mod /agentic-companion_0.43.0.zip .
COPY panel.py .
COPY static/ static/
USER 845:845
ENTRYPOINT ["python3", "-u", "/app/panel.py"]
