# uv pins the exact Python build, including the SQLite inside it; a newer uv brings a newer SQLite.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

### Stage 1: builder — installs Python and builds the venv ###
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS builder

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_PREFERENCE=only-managed

# --- Dependency layer (cached when lock files unchanged) ---
COPY .python-version pyproject.toml uv.lock /src/mcp-telegram/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --directory /src/mcp-telegram --frozen --no-dev --no-install-project

# --- Source layer (invalidated when src/ changes) ---
COPY . /src/mcp-telegram/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --directory /src/mcp-telegram --frozen --no-dev --no-editable


### Stage 2: runtime ###
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979

COPY --from=builder /opt/python /opt/python
COPY --from=builder /opt/venv /opt/venv
ENV HOME="/home/mcp-telegram" \
    XDG_CONFIG_HOME="/home/mcp-telegram/.config" \
    PATH="/opt/venv/bin:$PATH"

# SQLite before 3.51.3 can corrupt a WAL database: https://sqlite.org/wal.html#walresetbug
RUN --network=none python -c 'import sqlite3, ssl, sys, zoneinfo; assert sqlite3.sqlite_version_info >= (3, 51, 3), sqlite3.sqlite_version; zoneinfo.ZoneInfo("Asia/Almaty"); print(sys.version, ssl.OPENSSL_VERSION, sqlite3.sqlite_version); connection = sqlite3.connect(":memory:"); connection.execute("CREATE VIRTUAL TABLE smoke USING fts5(value)"); import _cffi_backend, cryptography.hazmat.bindings._rust, pydantic_core, ijson.backends.yajl2_c, rapidfuzz, rpds, mcp, jwt, starlette, uvicorn, telethon' \
    && mcp-telegram --help

COPY --chmod=755 deploy/scripts/healthcheck_daemon.py /usr/local/bin/healthcheck_daemon.py
COPY --chmod=755 deploy/scripts/healthcheck_http.py /usr/local/bin/healthcheck_http.py
COPY --chmod=755 deploy/scripts/healthcheck_all.sh /usr/local/bin/healthcheck_all.sh

RUN groupadd --gid 10001 mcp-telegram && \
    useradd --uid 10001 --gid mcp-telegram --create-home \
      --home-dir /home/mcp-telegram --shell /usr/sbin/nologin mcp-telegram && \
    install -d -o mcp-telegram -g mcp-telegram -m 700 /home/mcp-telegram/.config/mcp-telegram && \
    install -d -o mcp-telegram -g mcp-telegram -m 700 /srv/mcp-telegram/database

HEALTHCHECK --interval=30s --timeout=15s --start-period=30s --retries=3 \
  CMD ["/usr/local/bin/healthcheck_all.sh"]

USER 10001:10001

CMD ["mcp-telegram", "serve"]
