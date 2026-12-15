#!/bin/sh
# Mise à jour automatique sur le NAS Synology, depuis GitHub.
# À lancer par une tâche planifiée DSM (utilisateur root, toutes les 5 minutes) :
#   sh /volume1/docker/iphonetools/maj_auto_nas.sh
# Télécharge la branche main de github.com/xhumeau-sudo/Iphonetools. Si l'app a changé,
# met à jour les fichiers, puis reconstruit et redémarre le conteneur.
# Ne touche jamais à compose.yaml (réglages et mot de passe) ni au dossier data/.
REPO="xhumeau-sudo/Iphonetools"
BRANCH="${IPHONETOOLS_BRANCH:-main}"
FILES="VERSION Dockerfile docker-entrypoint.sh requirements.txt server.py livephoto_id.py maj_auto_nas.sh"

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1
mkdir -p data
LOG="$DIR/data/maj_auto.log"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# 1. Récupérer la dernière version publiée sur GitHub
if curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH" -o "$TMP/src.tgz" \
   && tar -xzf "$TMP/src.tgz" -C "$TMP"; then
  SRC="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  for f in $FILES; do
    if [ -f "$SRC/$f" ] && ! cmp -s "$SRC/$f" "$DIR/$f"; then
      cp "$SRC/$f" "$DIR/$f"
      echo "$(date '+%Y-%m-%d %H:%M:%S') fichier mis a jour : $f" >> "$LOG"
    fi
  done
else
  echo "$(date '+%Y-%m-%d %H:%M:%S') GitHub injoignable, on garde les fichiers actuels" >> "$LOG"
fi

# 2. Reconstruire seulement si quelque chose a changé depuis la dernière construction
HASH=$(cd "$DIR" && cat $FILES compose.yaml 2>/dev/null | md5sum | cut -d' ' -f1)
[ "$HASH" = "$(cat data/.build_hash 2>/dev/null)" ] && exit 0

if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi
echo "=== $(date '+%Y-%m-%d %H:%M:%S') construction de la v$(cat VERSION) ===" >> "$LOG"
if $DC -p iphonetools up -d --build >> "$LOG" 2>&1; then
  echo "$HASH" > data/.build_hash
  echo "OK" >> "$LOG"
else
  echo "ECHEC" >> "$LOG"
fi
