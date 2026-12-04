FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY proxy.py /app/proxy.py

EXPOSE 2375
CMD ["python", "-u", "/app/proxy.py"]
