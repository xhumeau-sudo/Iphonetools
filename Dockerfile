# Copie iPhone - image pour NAS (Synology DS220+, x86_64) ou tout Linux
FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends usbmuxd libusb-1.0-0 tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY VERSION server.py livephoto_id.py docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh

ENV IPHONETOOLS_HOST=0.0.0.0 \
    IPHONETOOLS_PORT=8765 \
    IPHONETOOLS_ROOT=/photos \
    IPHONETOOLS_DEST=/photos/Photos_iPhone \
    IPHONETOOLS_DATA=/data \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

# Appairages iPhone (« Faire confiance ») et journal des sauvegardes conservés ici
VOLUME ["/var/lib/lockdown", "/root/.pymobiledevice3", "/data"]
EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/version' % os.environ['IPHONETOOLS_PORT'])" || exit 1

# usbmuxd doit tourner dans le conteneur ; voir docker-entrypoint.sh
ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
