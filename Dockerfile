FROM factoriotools/factorio:2.0.77 AS base

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 845 -g 845 /factorio

FROM node:22-bookworm-slim AS companion
WORKDIR /companion
ADD --checksum=sha256:aa2811639d589cddbb25b17b367f7a36243b969ba945f333c6bb81e0f0a2f55c https://codeload.github.com/qwert21ant/factorio-codex/tar.gz/f8337c1c5941488bda88e9fdb3d44061595e43de /tmp/companion.tar.gz
RUN tar -xzf /tmp/companion.tar.gz --strip-components=1 \
    && npm ci --no-audit --no-fund && npm run build && npm prune --omit=dev

FROM base AS agent-mod
WORKDIR /package
COPY --from=companion /companion/mod/agentic-companion agentic-companion_0.42.0
COPY --from=companion /companion/LICENSE /companion/NOTICE.md agentic-companion_0.42.0/
RUN python3 -m zipfile -c /agentic-companion_0.42.0.zip agentic-companion_0.42.0

FROM base
WORKDIR /app
COPY --from=companion /usr/local/bin/node /usr/local/bin/node
COPY --from=companion /companion/node_modules /companion/node_modules
COPY --from=companion /companion/companion/dist /companion/companion/dist
COPY --from=companion /companion/companion/package.json /companion/companion/package.json
COPY --from=agent-mod /agentic-companion_0.42.0.zip .
COPY panel.py .
COPY static/ static/
USER 845:845
ENTRYPOINT ["python3", "-u", "/app/panel.py"]
