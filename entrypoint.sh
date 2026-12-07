#!/bin/sh
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
mkdir -p /config/logs /config/presets
if [ "$(stat -c %u:%g /config)" != "$PUID:$PGID" ] || [ -n "$(find /config \( ! -uid "$PUID" -o ! -gid "$PGID" \) -print -quit)" ]; then
  chown -R "$PUID:$PGID" /config
fi
umask "${UMASK:-002}"

# Keep access to the GPU: add the group that owns each /dev/dri node (render/video) to the runtime user.
GROUPS_ARG="$PGID"
for dev in /dev/dri/renderD* /dev/dri/card*; do
  [ -e "$dev" ] || continue
  g="$(stat -c %g "$dev")"
  case ",$GROUPS_ARG," in *",$g,"*) ;; *) GROUPS_ARG="$GROUPS_ARG,$g" ;; esac
done

RELOAD_ARGS=""
[ "${RELOAD:-0}" = "1" ] && RELOAD_ARGS="--reload --reload-dir /app"
exec setpriv --reuid="$PUID" --regid="$PGID" --groups="$GROUPS_ARG" \
  /opt/venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8484 --no-access-log $RELOAD_ARGS
