FROM factoriotools/factorio:2.0.77 AS base

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 845 -g 845 /factorio

FROM base AS agent-mod
WORKDIR /mod-build
ADD --checksum=sha256:d7565cf5386048575edb24a405d687195633b90e9a49143b23b7327f81ffdc3b https://codeload.github.com/linsyking/factorio-mcp/tar.gz/044d46c1ea13fc58db5b7325fa2b54af1be168f2 /tmp/factorio-mcp.tar.gz
RUN tar -xzf /tmp/factorio-mcp.tar.gz --strip-components=2 --wildcards '*/mod/factorio-mcp' \
    && mv factorio-mcp factorio-mcp_0.2.22 \
    && for file in LICENSE UPSTREAM.md README.md; do \
         tar -xOf /tmp/factorio-mcp.tar.gz "factorio-mcp-044d46c1ea13fc58db5b7325fa2b54af1be168f2/$file" > "factorio-mcp_0.2.22/$file" || exit 1; \
       done \
    && python3 -m zipfile -c /factorio-mcp_0.2.22.zip factorio-mcp_0.2.22

FROM base AS mcp-runtime
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
COPY --from=agent-mod /tmp/factorio-mcp.tar.gz /tmp/factorio-mcp.tar.gz
WORKDIR /mcp-runtime
RUN tar -xzf /tmp/factorio-mcp.tar.gz --strip-components=1 \
    && uv sync --python /usr/bin/python3 --frozen --no-dev --no-editable

FROM base
WORKDIR /app
COPY --from=mcp-runtime /mcp-runtime/.venv /mcp-runtime/.venv
COPY --from=agent-mod --chown=845:845 /factorio-mcp_0.2.22.zip .
COPY --chown=845:845 panel.py mcp_http.py .
COPY --chown=845:845 static/ static/
USER 845:845
ENTRYPOINT ["python3", "-u", "/app/panel.py"]
