FROM factoriotools/factorio:2.0.77 AS base

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 845 -g 845 /factorio

FROM node:22-bookworm-slim AS companion
WORKDIR /companion
ADD --checksum=sha256:75daf7e4bd8494d444502bb1da53c6f76ed508af101e20cb756cfd04cc19334c https://codeload.github.com/qwert21ant/factorio-codex/tar.gz/4ed789f51db7f52b0c1ae9e08c1778ac4a041c69 /tmp/companion.tar.gz
RUN tar -xzf /tmp/companion.tar.gz --strip-components=1 \
    && npm ci --no-audit --no-fund && npm run build && npm prune --omit=dev

FROM base AS agent-mod
WORKDIR /package
COPY --from=companion /companion/mod/agentic-companion agentic-companion_0.44.0
COPY --from=companion /companion/LICENSE /companion/NOTICE.md agentic-companion_0.44.0/
RUN python3 -m zipfile -c /agentic-companion_0.44.0.zip agentic-companion_0.44.0

# English names and descriptions of the game's prototypes, dumped by this
# image's own Factorio with the agent profile's game mods. The game API adds
# them to catalog answers (FACTORIO_PROTOTYPE_LOCALE_DIR).
FROM base AS prototype-locale
RUN install -d /tmp/dump/mods /prototype-locale \
    && printf '[path]\nread-data=__PATH__executable__/../../data\nwrite-data=/tmp/dump\n' > /tmp/dump/config.ini \
    && printf '{"mods":[{"name":"base","enabled":true},{"name":"elevated-rails","enabled":true},{"name":"quality","enabled":true},{"name":"space-age","enabled":true}]}' > /tmp/dump/mods/mod-list.json \
    && /opt/factorio/bin/x64/factorio -c /tmp/dump/config.ini --mod-directory /tmp/dump/mods --dump-prototype-locale \
    && cd /tmp/dump/script-output \
    && cp item-locale.json entity-locale.json recipe-locale.json fluid-locale.json technology-locale.json /prototype-locale/

FROM base
WORKDIR /app
ENV FACTORIO_PROTOTYPE_LOCALE_DIR=/app/prototype-locale
COPY --from=prototype-locale /prototype-locale prototype-locale/
COPY --from=companion /usr/local/bin/node /usr/local/bin/node
COPY --from=companion /companion/node_modules /companion/node_modules
COPY --from=companion /companion/companion/dist /companion/companion/dist
COPY --from=companion /companion/companion/package.json /companion/companion/package.json
COPY --from=agent-mod /agentic-companion_0.44.0.zip .
COPY panel.py .
COPY static/ static/
USER 845:845
ENTRYPOINT ["python3", "-u", "/app/panel.py"]
