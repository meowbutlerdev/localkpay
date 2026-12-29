# Local & CI sandbox image only — control plane (/_sandbox/*) has no auth; do not expose publicly.
# Always bind to loopback on the host: docker run --rm -p 127.0.0.1:8787:8787 ...
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN uv sync --frozen --no-dev \
    && useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app

ENV PATH="/app/.venv/bin:$PATH"

USER appuser

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import http.client; c = http.client.HTTPConnection('127.0.0.1', 8787, timeout=2); c.request('GET', '/health'); r = c.getresponse(); assert r.status == 200"

CMD ["localkpay", "serve", "--host", "0.0.0.0", "--port", "8787"]
