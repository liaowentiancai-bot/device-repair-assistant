FROM python:3.13.18-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 repair \
    && useradd --uid 10001 --gid repair --no-create-home --shell /usr/sbin/nologin repair

COPY *.py alembic.ini ./
COPY migrations ./migrations
COPY static ./static
COPY data/manuals.json ./data/manuals.json
COPY docker/container.py ./docker/container.py

USER 10001:10001
EXPOSE 8010
HEALTHCHECK --interval=10s --timeout=4s --start-period=15s --retries=5 \
    CMD ["python", "-c", "from urllib.request import ProxyHandler, build_opener; build_opener(ProxyHandler({})).open('http://127.0.0.1:8010/health/ready', timeout=3).close()"]
ENTRYPOINT ["python", "/app/docker/container.py"]
CMD ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8010", "--no-proxy-headers", "--no-access-log"]
