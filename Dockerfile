FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY pyproject.toml README.md ./
COPY agent_harness ./agent_harness
COPY frontend ./frontend

RUN pip install --upgrade pip \
 && pip install ".[redis,otel]"

RUN useradd -m harness \
 && mkdir -p /data/sessions \
 && chown -R harness:harness /data /app
USER harness

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"

CMD ["agent-harness"]
