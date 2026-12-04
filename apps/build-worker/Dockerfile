FROM moby/buildkit:v0.17.3 AS buildkit-bin

FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NIXPACKS_VERSION=1.41.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    git \
    && arch="$(dpkg --print-architecture)" \
    && case "${arch}" in \
        amd64) target="x86_64-unknown-linux-musl"; sha="0f55de7874507b9cf7502113120bd96f2ab6979f78d10eaf2eb2ade9207b3af6" ;; \
        arm64) target="aarch64-unknown-linux-musl"; sha="912bd02dd2bb6f9c3a9ed965fe8a68b4aa318dc7a2546e2eca6f2806a894ba39" ;; \
        *) echo "Unsupported arch: ${arch}" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://github.com/railwayapp/nixpacks/releases/download/v${NIXPACKS_VERSION}/nixpacks-v${NIXPACKS_VERSION}-${target}.tar.gz" -o /tmp/nixpacks.tar.gz \
    && echo "${sha}  /tmp/nixpacks.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/nixpacks.tar.gz -C /usr/local/bin nixpacks \
    && chmod 0755 /usr/local/bin/nixpacks \
    && rm -f /tmp/nixpacks.tar.gz \
    && nixpacks --version \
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
