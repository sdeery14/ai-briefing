# The image the scheduled jobs run from (ADR-008, RFC §9.3).
#
# It holds the `ai-briefing` command, the migrations, the contract schemas and the default
# configuration. It holds no data, no key and no local settings: the database, the export
# and the API key reach a container from outside, as mounts and environment.
#
# Both base images are pinned by digest. Changing either is a dependency change.

# python:3.12-slim-bookworm
ARG PYTHON_IMAGE=python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
# ghcr.io/astral-sh/uv:0.9.9, the version CI pins
ARG UV_IMAGE=ghcr.io/astral-sh/uv@sha256:f6e3549ed287fee0ddde2460a2a74a2d74366f84b04aaa34c1f19fec40da8652

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1
WORKDIR /app
# Dependencies first, exactly as locked, so a change to the source does not rebuild them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM ${PYTHON_IMAGE}
# A fixed, unprivileged user. The mounted directories must be writable by this id.
RUN groupadd --gid 10001 briefing \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin briefing
COPY --from=build /app/.venv /app/.venv
COPY migrations /app/migrations
COPY schemas /app/schemas
COPY config /app/config
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AI_BRIEFING_MIGRATIONS=/app/migrations \
    AI_BRIEFING_SCHEMAS=/app/schemas \
    AI_BRIEFING_CONFIG=/app/config \
    AI_BRIEFING_DATABASE=/data/ai_briefing.sqlite3 \
    AI_BRIEFING_EXPORT_DIR=/export
# Everything a job writes goes to these two mounts, so the root filesystem can be read-only.
VOLUME ["/data", "/export"]
WORKDIR /data
USER 10001:10001
ENTRYPOINT ["ai-briefing"]
CMD ["--help"]
