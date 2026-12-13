#!/bin/sh
set -eu

: "${TENANT_REDIS_ADMIN_PASSWORD:?TENANT_REDIS_ADMIN_PASSWORD must be set}"

ACL_FILE="/data/users.acl"
TMP_ACL="/data/users.acl.tmp"

# Preserve any dynamically provisioned proj_* ACL users across container restarts
touch "$ACL_FILE"
{
  printf 'user default off\n'
  printf 'user admin on >%s ~* &* +@all\n' "$TENANT_REDIS_ADMIN_PASSWORD"
  grep -E '^user proj_[a-zA-Z0-9_]+ ' "$ACL_FILE" || true
} >"$TMP_ACL"
chmod 600 "$TMP_ACL"
mv "$TMP_ACL" "$ACL_FILE"

exec redis-server \
  --aclfile "$ACL_FILE" \
  --maxmemory 256mb \
  --maxmemory-policy allkeys-lru \
  --appendonly yes \
  "$@"
