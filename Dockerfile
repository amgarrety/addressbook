FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /srv
# Tesseract reads scanned labels on this server; photos never leave it.
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
# Shown in the app (Settings, Your account, sidebar) and at /healthz. Set by the GitHub build.
ARG APP_BUILD="" APP_COMMIT="" APP_BUILT=""
ENV APP_BUILD=$APP_BUILD APP_COMMIT=$APP_COMMIT APP_BUILT=$APP_BUILT
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
# One worker on purpose: the login throttle and the daily notifier live in-process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
