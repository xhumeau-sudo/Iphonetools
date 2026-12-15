#!/bin/sh
# Démarre usbmuxd (pilote USB Apple pour Linux) puis l'application.
# Tout ce qui doit survivre à une reconstruction est rangé dans /data.
set -e
mkdir -p /data/lockdown /data/pymobiledevice3 /var/run /var/lib
rm -rf /var/lib/lockdown /root/.pymobiledevice3
ln -s /data/lockdown /var/lib/lockdown
ln -s /data/pymobiledevice3 /root/.pymobiledevice3
usbmuxd --user root --foreground --verbose &
exec python /app/server.py --no-browser
