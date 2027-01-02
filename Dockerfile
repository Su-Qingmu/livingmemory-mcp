# LivingMemory MCP (standalone) — AGPL-3.0
# Source code (AGPL section 13): https://github.com/Su-Qingmu/livingmemory-mcp
#
# Default entrypoint is the stdio MCP server, so run it attached:
#   docker build -t livingmemory-mcp .
#   docker run --rm -i -v livingmemory-data:/data livingmemory-mcp
# HTTP transport (publish on host loopback only, behind a reverse proxy):
#   docker run --rm -v livingmemory-data:/data -p 127.0.0.1:8000:8000 \
#     livingmemory-mcp --db /data/livingmemory.db \
#     --transport http --host 0.0.0.0 --port 8000
# Data (SQLite db + vector index + audit log) lives under /data; mount a
# volume there.  Environment: LM_DB_PATH (default /data/livingmemory.db),
# LM_TRANSPORT / LM_HOST / LM_PORT / LM_AUDIT_LOG, and the optional
# LM_EMBEDDING_* provider variables (unset = BM25-only).  See
# docs/standalone/deployment.md.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    LM_DB_PATH=/data/livingmemory.db

WORKDIR /app

COPY requirements.txt requirements-mcp.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-mcp.txt

# Only the standalone package ships in the image; upstream plugin code
# (core/, storage/, main.py, ...) is not imported by livingmemory/.
COPY livingmemory/ ./livingmemory/
COPY LICENSE NOTICE ./

RUN useradd --system --home-dir /app --shell /usr/sbin/nologin livingmemory \
    && mkdir -p /data \
    && chown -R livingmemory:livingmemory /app /data
USER livingmemory

VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["python", "-m", "livingmemory.mcp_server"]
CMD ["--db", "/data/livingmemory.db"]
