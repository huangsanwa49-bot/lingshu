# lingshu Hub。镜像固定版本，不用 latest（方案 7.4、7.5）。
# OCI 标签由构建参数传入；默认版本必须与 pyproject.toml / __version__ 一致。
ARG VERSION=1.1.0
ARG REVISION=unknown
ARG CREATED=2026-11-28T00:00:00Z

FROM ghcr.io/astral-sh/uv:0.11.21 AS uv

FROM python:3.12.16-slim-bookworm AS build
ARG VERSION
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_HTTP_RETRIES=8 UV_HTTP_TIMEOUT=120
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN test "$(python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')" = "${VERSION}"
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.12.16-slim-bookworm
ARG VERSION
ARG REVISION
ARG CREATED
LABEL org.opencontainers.image.title="lingshu-hub" \
      org.opencontainers.image.description="lingshu 家庭工具网关" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}" \
      org.opencontainers.image.source="https://github.com/huangsanwa49-bot/lingshu"
RUN groupadd --system --gid 10001 hub && useradd --system --uid 10001 --gid hub --no-create-home hub
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/src /app/src
COPY config /app/config
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 LINGSHU_VERSION="${VERSION}"
USER hub
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"
CMD ["lingshu-hub", "serve"]
