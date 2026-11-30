FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PHAROS_APP_ROOT=/app

WORKDIR /app

COPY pyproject.toml ./
COPY src/ src/
RUN pip install --no-cache-dir . && useradd --system --no-create-home pharos

COPY alembic.ini pharos_staking.json ./
COPY alembic/ alembic/

USER pharos
