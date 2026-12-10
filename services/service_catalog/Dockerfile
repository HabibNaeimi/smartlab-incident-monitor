FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 smartlab \
    && mkdir -p /var/lib/smartlab/service-catalog \
    && chown smartlab:smartlab /var/lib/smartlab/service-catalog

COPY common ./common
COPY services/service_catalog ./services/service_catalog
COPY scripts/f03_smoke.py ./scripts/f03_smoke.py

USER smartlab
EXPOSE 8081
CMD ["python", "-m", "services.service_catalog.main", "--host", "0.0.0.0", "--port", "8081", "--snapshot", "/var/lib/smartlab/service-catalog/catalog.json"]
