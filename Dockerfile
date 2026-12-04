# GridFlock web configurator (Fly.io / any container host)

# Bambu Studio printer/filament/process profiles, needed to write complete 3MF project
# settings. Fetched at build time from the pinned Bambu Studio release (AGPL-3.0); not vendored.
FROM alpine/git:2.47.2 AS profiles
ARG BAMBU_TAG=v02.09.02.62
RUN git clone --depth 1 --branch ${BAMBU_TAG} --filter=blob:none --sparse \
        https://github.com/bambulab/BambuStudio.git /bs \
 && cd /bs && git sparse-checkout set resources/profiles/BBL

FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.15 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 \
    GRIDFLOCK_BAMBU_PROFILES=/opt/bambu/BBL
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY web ./web
COPY jobs ./jobs
RUN uv sync --frozen --no-dev
COPY --from=profiles /bs/resources/profiles/BBL /opt/bambu/BBL
EXPOSE 8080
CMD ["/app/.venv/bin/gridflock-web", "--host", "0.0.0.0", "--port", "8080"]
