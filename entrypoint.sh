#!/bin/sh
# Start as root only long enough to make the data folder writable for the
# unprivileged "app" user (older versions ran as root and created root-owned
# files), then drop privileges.
set -e
DATA_DIR="${DATA_DIR:-/data}"
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR"
  chown -R app:app "$DATA_DIR"
  exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
