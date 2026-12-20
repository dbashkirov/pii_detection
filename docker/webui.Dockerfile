FROM ghcr.io/open-webui/open-webui@sha256:74093dadc9c6aabc23987a74fd8c2fb8d995b1a5b22e83b0036fb9d6af590e8c
COPY dialog_webui.py dialog_tasks.py /app/backend/
# Preserve the image's secret initialization, worker settings and normal startup.
RUN grep -q 'open_webui.main:app' /app/backend/start.sh \
    && sed -i 's/open_webui.main:app/dialog_webui:app/g' /app/backend/start.sh
