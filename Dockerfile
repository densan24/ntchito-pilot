FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Africa/Blantyre

# fonts-dejavu-core gives a serif fallback for cover-letter PDFs on Linux.
# libgomp1 is required by onnxruntime (used by RapidOCR for advert screenshots).
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      fontconfig \
      fonts-dejavu-core \
      fonts-liberation \
      libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY config.yaml ./

# Non-root runtime user; mounted volumes (data/credentials/logs/outbox) must be writable.
RUN useradd -m -u 1000 jobbot && mkdir -p /app/data /app/credentials /app/logs /app/outbox /app/documents
USER jobbot

# Polls Telegram, scrapes on schedule, drafts, and sends only after you tap Approve.
CMD ["python", "-m", "app.main", "autopilot"]
