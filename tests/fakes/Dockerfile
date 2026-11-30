ARG TEST_BASE_IMAGE=overmind-local:latest
FROM ${TEST_BASE_IMAGE}
COPY --from=ghcr.io/astral-sh/uv:0.11.24 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /code/
RUN uv sync --frozen --group test --no-dev --no-install-project --no-editable --compile-bytecode
