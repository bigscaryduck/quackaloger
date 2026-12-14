#!/bin/sh
# Drop to PUID/PGID (Unraid default 99:100) so library links and generated
# files get the right owner, apply UMASK, then run the app.
set -e

PUID="${PUID:-99}"
PGID="${PGID:-100}"
UMASK="${UMASK:-002}"

umask "$UMASK"
mkdir -p /config
# Only /config must belong to the app user. /data keeps the host's permissions.
chown -R "$PUID:$PGID" /config 2>/dev/null || true

echo "Quackaloger: running as ${PUID}:${PGID} (umask ${UMASK}) on port ${QUACK_PORT:-8080}"
exec gosu "${PUID}:${PGID}" "$@"
