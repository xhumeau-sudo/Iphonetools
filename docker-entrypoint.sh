#!/bin/sh
# Démarre usbmuxd (pilote USB Apple pour Linux) puis l'application.
set -e
mkdir -p /var/run /var/lib/lockdown /data
usbmuxd --user root --foreground --verbose &
exec python /app/server.py --no-browser
