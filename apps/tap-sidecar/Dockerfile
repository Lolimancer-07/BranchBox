FROM python:3.12.8-slim-bookworm

LABEL branchbox.prewarmed="true" \
      branchbox.role="tap-sidecar"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN addgroup --system --gid 1001 tapgrp \
    && adduser --system --uid 1001 --ingroup tapgrp tapuser

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=tapuser:tapgrp tap_proxy.py .
RUN python -m compileall -q /app/tap_proxy.py /usr/local/lib/python3.12/site-packages

USER tapuser
EXPOSE 8081

CMD ["python", "-u", "tap_proxy.py"]
