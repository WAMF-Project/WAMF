# Review and refresh the Linux/AMD64 base digest for OS security updates.
FROM python:3.14.11-slim-trixie@sha256:fdf871d39d588d384e803adde1436664fd3edef1edee65e75385d6336ab6f55b

WORKDIR /app

# Apply only the reviewed Debian security updates. Refresh these exact pins
# together with the base digest when trixie-security rotates package versions.
RUN apt-get update \
    && apt-get install -y --only-upgrade --no-install-recommends \
        login.defs=1:4.17.5-0+deb13u1 \
        passwd=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints-tooling.txt ./
COPY scripts/bootstrap-pip.sh ./scripts/bootstrap-pip.sh
RUN sh scripts/bootstrap-pip.sh python \
    && python -m pip --disable-pip-version-check install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && python -m pip check \
    && python -m pip --disable-pip-version-check uninstall --yes pip \
    && python -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('pip') is not None)"

COPY model.tflite .
COPY models/ ./models/
COPY birdnames.db .
COPY speciesid.py .
COPY webui.py .
COPY wamf_paths.py .
COPY version.py .
COPY retention.py .
COPY integrations/ ./integrations/
COPY app/ ./app/
COPY routes/ ./routes/
COPY templates/ ./templates/
COPY static/ ./static/

# Keep the bootstrap example outside the bind-mounted config directory.
COPY config/config.yml.example /usr/local/share/wamf/config.yml.example
COPY scripts/docker-entrypoint.sh /usr/local/bin/wamf-entrypoint

EXPOSE 7767

ENTRYPOINT ["sh", "/usr/local/bin/wamf-entrypoint"]

CMD ["python", "./speciesid.py"]
