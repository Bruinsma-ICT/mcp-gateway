FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MCPGW_CONFIG=/app/config.yaml

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mcpgw ./mcpgw
COPY config/config.yaml ./config.yaml

RUN useradd -r -u 10001 gw && mkdir -p /data && chown gw /data
USER 10001
EXPOSE 8080

CMD ["uvicorn", "mcpgw:app_from_env", "--factory", "--host", "0.0.0.0", "--port", "8080", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
