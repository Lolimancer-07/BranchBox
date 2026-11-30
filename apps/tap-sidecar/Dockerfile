FROM python:3.12-slim-bookworm

LABEL branchbox.prewarmed="true" \
      branchbox.role="tap-sidecar"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY tap_proxy.py .

EXPOSE 8081

CMD ["python", "-u", "tap_proxy.py"]
