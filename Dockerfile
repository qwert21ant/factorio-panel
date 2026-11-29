FROM factoriotools/factorio:2.0.77

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o 845 -g 845 /factorio

WORKDIR /app
COPY --chown=845:845 panel.py .
COPY --chown=845:845 static/ static/
USER 845:845
ENTRYPOINT ["python3", "-u", "/app/panel.py"]
