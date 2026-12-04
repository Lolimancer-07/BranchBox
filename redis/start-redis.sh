#!/bin/sh
set -eu

: "${REDIS_ORCHESTRATOR_PASSWORD:?REDIS_ORCHESTRATOR_PASSWORD must be set}"
: "${REDIS_TAP_PASSWORD:?REDIS_TAP_PASSWORD must be set}"

cat >/tmp/users.acl <<EOF
user default off
user orchestrator on >${REDIS_ORCHESTRATOR_PASSWORD} ~* &* +@all
user tap on >${REDIS_TAP_PASSWORD} ~branchbox:tap:* ~branchbox:upstream_port:* ~branchbox:activity:* -@all +ping +info +auth +hello +client +select +quit +reset +xadd +get +set +expire
EOF
chmod 600 /tmp/users.acl

exec redis-server --aclfile /tmp/users.acl "$@"
