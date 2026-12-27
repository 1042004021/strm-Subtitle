# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    DB_PATH=/data/state.db

# ca-certificates: HTTPS 证书
# tzdata: 时区支持
# p7zip-full / libarchive-tools(bsdtar): 解压伪射手的 RAR / 7z / ZIP 字幕包
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata p7zip-full libarchive-tools \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app /data \
    && chown -R app:app /app /data

WORKDIR /app

# 项目零第三方 Python 依赖，只需拷贝源码
COPY --chown=app:app app ./app

USER app
VOLUME ["/data"]

# 默认常驻模式（按 SCAN_INTERVAL_MINUTES 循环）；可覆盖为：
#   docker compose run --rm emby-subtitle python -m app --check
#   docker compose run --rm emby-subtitle python -m app --once --dry-run
CMD ["python", "-m", "app"]
