#!/bin/sh
# Mise à jour automatique sur le NAS Synology.
# À lancer par une tâche planifiée DSM (utilisateur root, toutes les 5 minutes) :
#   sh /volume1/docker/iphonetools/maj_auto_nas.sh
# Si un fichier de l'app a changé depuis la dernière construction, reconstruit et
# redémarre le conteneur. Sinon ne fait rien.
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1
mkdir -p data
HASH=$(cat VERSION Dockerfile docker-entrypoint.sh requirements.txt server.py livephoto_id.py compose.yaml 2>/dev/null | md5sum | cut -d' ' -f1)
[ "$HASH" = "$(cat data/.build_hash 2>/dev/null)" ] && exit 0

if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
echo "=== $(date '+%Y-%m-%d %H:%M:%S') mise a jour vers v$(cat VERSION) ===" >> data/maj_auto.log
if $DC -p iphonetools up -d --build >> data/maj_auto.log 2>&1; then
  echo "$HASH" > data/.build_hash
  echo "OK" >> data/maj_auto.log
else
  echo "ECHEC" >> data/maj_auto.log
fi
