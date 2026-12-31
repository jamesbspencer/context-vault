# memd: MCP memory server (StreamableHTTP on :7811), pgvector-backed.
# Reconstructed 2026-11-05 from the memd:20261104172441 image history after the
# /opt/memd wipe; the original Dockerfile was lost.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30
# The embedding model: baked in by the build stage and named to the runtime (set it in one place).
ARG MEMD_MODEL=BAAI/bge-small-en-v1.5

FROM ${PYTHON_IMAGE} AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY memd/requirements.txt memd/constraints.txt /tmp/
RUN python -m venv /venv \
 && /venv/bin/pip install -r /tmp/requirements.txt -c /tmp/constraints.txt
# Bake the embedding model in so the runtime can stay offline (HF_HUB_OFFLINE=1).
ARG MEMD_MODEL
ARG MEMD_RERANKER_MODEL=""
RUN /venv/bin/python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='${MEMD_MODEL}', cache_dir='/models')" \
 && if [ -n "${MEMD_RERANKER_MODEL}" ]; then \
      /venv/bin/python -c "from fastembed.rerank.cross_encoder import TextCrossEncoder; TextCrossEncoder(model_name='${MEMD_RERANKER_MODEL}', cache_dir='/models')"; \
    fi \
 && chmod -R a+rX /models
COPY memd /app/memd
RUN rm -f /app/memd/requirements.txt /app/memd/constraints.txt \
 && find /app -name __pycache__ -prune -exec rm -rf {} + \
 && chmod -R a+rX /app

FROM ${PYTHON_IMAGE}
# Re-declared (no default) so the runtime loads the model that was baked in.
ARG MEMD_MODEL
LABEL org.opencontainers.image.title=memd \
      org.opencontainers.image.description="Local-only memory service for AI coding assistants"
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /venv /venv
COPY --from=build /models /models
COPY --from=build /app /app
ENV PATH=/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    ORT_DISABLE_TELEMETRY=1 \
    MEMD_MODEL_DIR=/models \
    MEMD_MODEL=${MEMD_MODEL}
USER 65534:65534
EXPOSE 7811
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7811/healthz', timeout=4).status == 200 else 1)"]
CMD ["python", "-m", "memd.server"]
