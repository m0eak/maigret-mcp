#!/bin/sh
# PUID/PGID aware entrypoint (linuxserver.io style).
#
# The image starts as root only long enough to align the `appuser` uid/gid with
# the PUID/PGID you pass in, fix ownership of the reports volume, and then drop
# privileges via gosu. If the container is already started as a non-root user we
# skip all of that and simply exec the command.
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    current_uid="$(id -u appuser)"
    current_gid="$(id -g appuser)"

    if [ "$current_gid" != "$PGID" ]; then
        groupmod -o -g "$PGID" appuser
    fi

    if [ "$current_uid" != "$PUID" ]; then
        usermod -o -u "$PUID" appuser
    fi

    # The reports directory is usually a bind mount owned by the host's user
    # (on Unraid that is nobody:users -> 99:100 by default). Align it with the
    # runtime uid/gid so Maigret can write run directories.
    if [ -d /app/reports ]; then
        chown -R "$PUID:$PGID" /app/reports
    fi

    exec gosu appuser "$@"
fi

exec "$@"