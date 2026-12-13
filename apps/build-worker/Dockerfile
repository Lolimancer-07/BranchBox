FROM moby/buildkit:v0.17.3 AS buildkit-bin

FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RAILPACK_VERSION=0.46.1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    && arch="$(dpkg --print-architecture)" \
    && case "${arch}" in \
        amd64) target="x86_64-unknown-linux-musl" ;; \
        arm64) target="arm64-unknown-linux-musl" ;; \
        *) echo "Unsupported arch: ${arch}" >&2; exit 1 ;; \
       esac \
    && dl() { \
         url="$1"; out="$2"; \
         curl -fsSL --connect-timeout 6 --max-time 90 "$url" -o "$out" && return 0; \
         for ip in $(getent ahostsv4 release-assets.githubusercontent.com | awk '{print $1}' | sort -u); do \
           curl -fsSL --connect-timeout 5 --max-time 90 --resolve "release-assets.githubusercontent.com:443:${ip}" "$url" -o "$out" && return 0; \
         done; \
         curl -4fsSL --connect-timeout 15 --max-time 120 --retry 2 "$url" -o "$out"; \
       } \
    && archive="railpack-v${RAILPACK_VERSION}-${target}.tar.gz" \
    && dl "https://github.com/railwayapp/railpack/releases/download/v${RAILPACK_VERSION}/${archive}" "/tmp/${archive}" \
    && dl "https://github.com/railwayapp/railpack/releases/download/v${RAILPACK_VERSION}/checksums.txt" "/tmp/railpack-checksums.txt" \
    && cd /tmp && grep " ${archive}$" railpack-checksums.txt | sha256sum -c - \
    && tar -xzf "/tmp/${archive}" -C /usr/local/bin railpack \
    && chmod 0755 /usr/local/bin/railpack \
    && rm -f "/tmp/${archive}" /tmp/railpack-checksums.txt \
    && railpack --version \
    && rm -rf /var/lib/apt/lists/*

COPY --from=buildkit-bin /usr/bin/buildctl /usr/local/bin/buildctl

RUN addgroup --system --gid 1001 builder \
    && adduser --system --uid 1001 --ingroup builder --home /home/builder builder \
    && mkdir -p /home/builder/.docker \
    && chown -R builder:builder /home/builder

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=builder:builder worker.py /app/worker.py

ENV HOME=/home/builder \
    DOCKER_CONFIG=/home/builder/.docker
USER builder
EXPOSE 8090
CMD ["python", "-u", "/app/worker.py"]
