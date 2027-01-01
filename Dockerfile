FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY pyproject.toml README.md ./
COPY agent_harness ./agent_harness
COPY frontend ./frontend

# PIP_INDEX_URL 可覆盖为镜像源（如国内 aliyun/tuna）加速构建，默认官方源
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --upgrade pip --index-url "$PIP_INDEX_URL" \
 && pip install ".[redis,otel]" --index-url "$PIP_INDEX_URL"

RUN useradd -m harness \
 && mkdir -p /data/sessions \
 && chown -R harness:harness /data /app
USER harness

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"

CMD ["agent-harness"]
