FROM python:3.11-slim

# lxml needs these at build time
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libxml2-dev \
    libxslt-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates/ templates/

ENV PORT=8080
EXPOSE 8080

CMD hypercorn app:app --bind 0.0.0.0:$PORT
