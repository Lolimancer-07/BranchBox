FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    git \
    && git config --system --add safe.directory '*' \
    && rm -rf /var/lib/apt/lists/*

RUN addgroup --system --gid 1001 appgrp \
    && adduser --system --uid 1001 --ingroup appgrp appuser

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appgrp alembic.ini ./
COPY --chown=appuser:appgrp app ./app

RUN mkdir -p /tmp/branchbox-sandboxes /tmp/branchbox-git-cache /data \
    && chown -R appuser:appgrp /tmp/branchbox-sandboxes /tmp/branchbox-git-cache /data /app

USER appuser
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
