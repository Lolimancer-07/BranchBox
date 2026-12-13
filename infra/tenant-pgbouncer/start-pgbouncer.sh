#!/bin/sh
set -eu

: "${TENANT_PG_HOST:=tenant-postgres}"
: "${TENANT_PG_PORT:=5432}"
: "${TENANT_PG_ADMIN_USER:=postgres}"
: "${TENANT_PG_ADMIN_PASSWORD:?TENANT_PG_ADMIN_PASSWORD must be set}"

mkdir -p /tmp/pgbouncer
chmod 700 /tmp/pgbouncer

ESC_PASS=$(printf '%s' "$TENANT_PG_ADMIN_PASSWORD" | sed 's/"/""/g')
cat >/tmp/pgbouncer/userlist.txt <<EOF
"${TENANT_PG_ADMIN_USER}" "${ESC_PASS}"
EOF
chmod 600 /tmp/pgbouncer/userlist.txt

cat >/tmp/pgbouncer/pgbouncer.ini <<EOF
[databases]
* = host=${TENANT_PG_HOST} port=${TENANT_PG_PORT}

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 6432
auth_type = scram-sha-256
auth_file = /tmp/pgbouncer/userlist.txt
auth_user = ${TENANT_PG_ADMIN_USER}
auth_query = SELECT usename, passwd FROM pg_shadow WHERE usename=\$1
pool_mode = transaction
max_client_conn = 300
default_pool_size = 15
min_pool_size = 0
reserve_pool_size = 5
server_reset_query = DISCARD ALL
ignore_startup_parameters = extra_float_digits,options
admin_users = ${TENANT_PG_ADMIN_USER}
pidfile = /tmp/pgbouncer/pgbouncer.pid
EOF
chmod 600 /tmp/pgbouncer/pgbouncer.ini

exec pgbouncer /tmp/pgbouncer/pgbouncer.ini
