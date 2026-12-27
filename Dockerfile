FROM node:24.22.3-bookworm-slim AS node
FROM node AS remotion
WORKDIR /composer
COPY remotion-composer/package*.json ./
RUN npm ci --no-fund --no-audit

FROM node AS hyperframes
RUN npm install -g --no-audit --no-fund hyperframes@0.10.78

FROM python:3.12-slim-bookworm AS python
WORKDIR /opt/openmontage
ENV VENV_DIR=/opt/venv PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends make
COPY Makefile requirements*.txt ./
# The upstream simulator imports a fixture that imports pytest.
RUN make install-dev

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium-headless-shell ffmpeg fonts-noto-cjk fonts-liberation make tini \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=hyperframes /usr/local/lib/node_modules/hyperframes /usr/local/lib/node_modules/hyperframes
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && command -v flock
COPY --from=python /opt/venv /opt/venv
WORKDIR /opt/openmontage
COPY --from=remotion /composer/node_modules remotion-composer/node_modules
# Pi starts only the configured Studio service, with an optional restricted key.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*
COPY . .
ENV VIRTUAL_ENV=/opt/venv PATH=/opt/openmontage/deploy/bin:/opt/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 npm_config_offline=true BACKLOT_HOST=0.0.0.0 \
    HYPERFRAMES_BROWSER_PATH=/usr/bin/chromium-headless-shell HYPERFRAMES_NO_TELEMETRY=1 \
    HF_CLI_TELEMETRY_DISABLED=1 OPENMONTAGE_PROJECTS_DIR=/data/projects
RUN for bin in remotion hyperframes ffmpeg; do ln -s render "deploy/bin/$bin"; done \
    && useradd -m -u 1000 montage && mkdir -p .backlot remotion-composer/projects /data/projects \
    && chown montage .backlot remotion-composer/projects /data/projects
USER montage
RUN npx --offline hyperframes --version && ffprobe -version && test -x "$HYPERFRAMES_BROWSER_PATH"
EXPOSE 4750
HEALTHCHECK --interval=20s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4750/api/health', timeout=3)"
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "backlot", "serve"]
