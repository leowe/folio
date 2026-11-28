FROM python:3.12-alpine

WORKDIR /app
COPY app/ ./app/
COPY static/ ./static/

ENV HOST=0.0.0.0 \
    PORT=8090 \
    DB_PATH=/data/instapaper.db \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8090

CMD ["python3", "-m", "app.server"]
