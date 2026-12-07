FROM python:3.11-slim
WORKDIR /app

# ── Зависимости (кешируются отдельно от кода) ────────────────────────────────
COPY docker/pii_service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# curl нужен для healthcheck в docker-compose
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# ── Скачать модель с HF Hub  ─────────────────────────────────────────────────
ARG PII_MODEL_REVISION=6e8910613a7f58d4c57048dd0d39ab4994c1fb3c
RUN python -c "import os; from huggingface_hub import snapshot_download; os.symlink(snapshot_download('alrosait/spacy_ru_core_news_lg_pii', revision=os.environ['PII_MODEL_REVISION']), '/opt/pii-model')"

# ── FastAPI приложение ───────────────────────────────────────────────────────
COPY pii_detector/ /app/pii_detector/
COPY docker/pii_service/*.py /app/docker/pii_service/

ENV PYTHONPATH="/app"
ENV PII_SPACY_MODEL_PATH="/opt/pii-model"

EXPOSE 5001
CMD ["uvicorn", "docker.pii_service.main:app", "--host", "0.0.0.0", "--port", "5001"]
