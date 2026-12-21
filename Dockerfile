FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .
COPY static ./static
COPY entrypoint.sh .

RUN addgroup -S -g 1000 miru && adduser -S -u 1000 -G miru miru \
    && apk add --no-cache su-exec \
    && chmod +x /app/entrypoint.sh \
    && mkdir -p /data

EXPOSE 8787
VOLUME ["/data"]
ENTRYPOINT ["/app/entrypoint.sh"]
