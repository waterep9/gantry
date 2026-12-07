FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    GANTRY_DATA_DIR=/data \
    GANTRY_DB_PATH=/data/gantry.db

WORKDIR /app

# 先只拷贝打包元数据与源码：改文档不会让依赖层失效
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# 非 root 运行；/data 作为唯一可写目录
RUN useradd --create-home --uid 10001 gantry \
    && mkdir -p /data \
    && chown -R gantry:gantry /data /app
USER gantry

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=5 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=2).status==200 else 1)"

ENTRYPOINT ["sh", "/app/docker/entrypoint.sh"]
CMD ["serve"]
