FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN addgroup --system --gid 1001 proxygrp \
    && adduser --system --uid 1001 --ingroup proxygrp proxyuser

WORKDIR /app
COPY --chown=proxyuser:proxygrp proxy.py /app/proxy.py

USER proxyuser
EXPOSE 3128
CMD ["python", "-u", "/app/proxy.py"]
