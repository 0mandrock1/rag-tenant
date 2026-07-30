FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    # BLAS and OpenMP make the same mistake onnxruntime does: they size their
    # thread pools from the host's core count, not the cgroup quota. Pinning
    # them to one keeps each uvicorn worker to one CPU's worth of work.
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1

WORKDIR /app

# Requirements first so the dependency layer survives source changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY migrations/ ./migrations/
COPY rag_tenant/ ./rag_tenant/
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

RUN useradd --system --uid 10001 --create-home appuser \
    && mkdir -p /models && chown -R appuser:appuser /models /app
USER appuser

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["uvicorn", "rag_tenant.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
