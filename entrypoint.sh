#!/bin/sh
set -eu
chown -R miru:miru /data
exec su-exec miru:miru python -u /app/server.py
