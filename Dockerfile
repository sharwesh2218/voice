FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
        libglib2.0-0 \
        libsndfile1 \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

# ── IMPORTANT: Remove .env if it was accidentally included in the build context.
# ── In production, ALL env vars come from Coolify/Docker/VPS — never from a file.
RUN rm -f .env

# ── Ensure the ui/ directory exists (static dashboard)
RUN mkdir -p /app/ui

EXPOSE 8000

CMD ["sh", "start.sh"]
