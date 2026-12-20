FROM python:3.13-slim AS morphology
RUN pip install --no-cache-dir --no-compile --target=/morph \
    pymorphy3==2.0.6 pymorphy3-dicts-ru==2.4.417150.4580142 dawg2-python==0.9.0
RUN install -d -m 0700 /registry/store

FROM python:3.13-slim AS documents
COPY requirements-files.txt /tmp/
RUN pip install --no-cache-dir --no-compile --target=/file-deps -r /tmp/requirements-files.txt
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core

FROM ghcr.io/berriai/litellm:v1.112.2@sha256:3c608333c550304e7fbfa2bcfc0cb9d6a901bba99d9b797d0ea1e3dcb268ed6f
COPY --from=morphology /morph/ /app/.venv/lib/python3.13/site-packages/
COPY --from=morphology --chown=65532:65532 /registry/ /var/lib/pii-names/
COPY --from=documents /file-deps/ /opt/file-deps/
COPY --from=documents /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf
COPY pii_documents/ /app/pii_documents/
