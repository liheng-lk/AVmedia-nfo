FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    AVMEDIA_CONFIG=/app/config/config.yaml

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        tzdata \
        ca-certificates \
        curl \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY pyproject.toml README.md /app/
COPY config/ /app/config/
COPY avmedia/ /app/avmedia/
RUN pip install --no-cache-dir --no-deps -e /app

RUN mkdir -p /app/data /app/logs /media/adult

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8090/api/health || exit 1

CMD ["avmedia", "serve"]
