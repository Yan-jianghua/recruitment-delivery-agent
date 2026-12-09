# 多服务共用 Python 后端运行镜像（业务服务 / 模型网关 / 检索 / MCP / Agent）
FROM python:3.12-slim

ARG PIP_INDEX_URL=""

WORKDIR /srv/rda

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt ./
RUN if [ -n "$PIP_INDEX_URL" ]; then \
      python -m pip install --no-cache-dir -i "$PIP_INDEX_URL" -r requirements.txt; \
    else \
      python -m pip install --no-cache-dir -r requirements.txt; \
    fi

COPY app ./app
COPY services ./services
COPY migrations ./migrations
COPY alembic.ini pyproject.toml ./

EXPOSE 8000 8001 8002 8003 8004

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
