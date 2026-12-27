# ModelHarbor service and host agent in one image (docs/architecture.md, "Deployment").
# Build: docker build --build-arg COMMIT="$(git rev-parse HEAD)" -t modelharbor .
# Run: see README.md, "Run with Docker".
# No secret is passed at build time or baked in: secrets come from the environment at run time.

# CI can pull the same Docker Official Images from another registry.
ARG OFFICIAL_IMAGES=docker.io/library

# 1. The UI.
FROM ${OFFICIAL_IMAGES}/node:22-bookworm-slim AS ui
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# 2. The Python package, with the UI inside the wheel (backend/hatch_build.py), and its
#    locked dependencies plus the postgres extra in a virtual environment.
FROM ${OFFICIAL_IMAGES}/python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.18 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1
WORKDIR /src/backend
COPY backend/ ./
COPY --from=ui /src/frontend/dist /src/frontend/dist
# The commit this image is built from, which it then reports. The build context has no .git to
# read it from; left out, the image says that its commit is not known.
ARG COMMIT=""
RUN uv venv /opt/modelharbor \
 && uv export --frozen --no-dev --extra postgres --no-emit-project --no-hashes -o /tmp/req.txt \
 && uv pip install --python /opt/modelharbor/bin/python -r /tmp/req.txt \
 && MODELHARBOR_REQUIRE_UI=1 MODELHARBOR_BUILD_COMMIT="$COMMIT" \
    uv build --wheel --out-dir /tmp/wheel \
 && uv pip install --python /opt/modelharbor/bin/python --no-deps /tmp/wheel/*.whl

# 3. The runtime: no build tools, no source tree.
FROM ${OFFICIAL_IMAGES}/python:3.12-slim-bookworm
COPY --from=build /opt/modelharbor /opt/modelharbor
# App files are root-owned and world-readable; the home folder (config/harbor.yml and the
# SQLite database under data/) and /tiers are writable by any user id, so the container runs
# as the default user or as any `--user uid:gid` that owns the mounted volumes.
RUN mkdir -p /var/lib/modelharbor /tiers \
 && chmod 1777 /var/lib/modelharbor /tiers
ENV PATH=/opt/modelharbor/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    MODELHARBOR_HOME=/var/lib/modelharbor \
    MODELHARBOR_HOST=0.0.0.0 \
    MODELHARBOR_PORT=8765 \
    HOME=/tmp \
    HF_HOME=/tmp/huggingface
VOLUME ["/var/lib/modelharbor"]
EXPOSE 8765
USER 10001:10001
# Not /api/health, which fails while the database is away: an orchestrator would then restart the
# service, end its jobs and not bring the database back.
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/live' % os.environ.get('MODELHARBOR_PORT', '8765'), timeout=4)"]
CMD ["modelharbor"]
