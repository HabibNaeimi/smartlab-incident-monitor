FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 smartlab \
    && mkdir -p /var/lib/smartlab/device-catalog \
    && chown smartlab:smartlab /var/lib/smartlab/device-catalog

COPY common ./common
COPY services/device_catalog ./services/device_catalog
COPY scripts/f04_smoke.py ./scripts/f04_smoke.py

USER smartlab
EXPOSE 8082
CMD ["python", "-m", "services.device_catalog.main", "--host", "0.0.0.0", "--port", "8082", "--snapshot", "/var/lib/smartlab/device-catalog/catalog.json"]
