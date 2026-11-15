# The Hivewise team server image: `kb server` over the team's Postgres store.
# Build it from the repository root: docker build -f deploy/compose/Dockerfile .
FROM python:3.12.16-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.9.30 /uv /uvx /bin/

# The image's own Python, never a downloaded one; the venv at /app/.venv.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# The workspace root and every member: `--locked` checks the lock against all of them.
COPY pyproject.toml uv.lock ./
COPY core core
COPY adapters adapters
COPY connectors connectors
COPY harvester harvester
COPY evals evals
COPY server server

# The kb CLI with the server extra; no dev group, so no pytest.
RUN uv sync --locked --no-dev --package hivewise-harvester --extra server

RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin hivewise

ENV PATH="/app/.venv/bin:$PATH"

USER hivewise

EXPOSE 8787

ENTRYPOINT ["kb"]
CMD ["server", "--dir", "/config"]
