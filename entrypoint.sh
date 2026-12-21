#!/bin/sh
set -e

PUID=${PUID:-1000}
PGID=${PGID:-1000}

echo "[binder] Starting with PUID=${PUID} PGID=${PGID}"

# Create group if needed
if ! getent group binder > /dev/null 2>&1; then
    addgroup -g "${PGID}" -S binder 2>/dev/null || addgroup -S binder
fi

# Create user if needed
if ! getent passwd binder > /dev/null 2>&1; then
    adduser -u "${PUID}" -G binder -S -D binder 2>/dev/null || adduser -G binder -S -D binder
fi

# Fix ownership of writable dirs
chown -R binder:binder /config /work 2>/dev/null || true

exec su-exec binder "$@"
