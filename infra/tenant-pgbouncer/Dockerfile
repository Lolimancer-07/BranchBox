FROM alpine:3.21

RUN apk add --no-cache pgbouncer postgresql17-client \
    && (id -u pgbouncer >/dev/null 2>&1 || adduser -D -H pgbouncer) \
    && mkdir -p /tmp/pgbouncer /var/run/pgbouncer \
    && chown -R pgbouncer:pgbouncer /tmp/pgbouncer /var/run/pgbouncer

COPY start-pgbouncer.sh /usr/local/bin/start-pgbouncer.sh
RUN chmod 0755 /usr/local/bin/start-pgbouncer.sh

USER pgbouncer
EXPOSE 6432

ENTRYPOINT ["/usr/local/bin/start-pgbouncer.sh"]
