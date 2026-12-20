# Iphonetools

Application web pour copier les photos d'un iPhone vers le NAS Synology, avec les vrais noms
d'albums, puis libérer de l'espace sur l'iPhone.

- `server.py` : l'application (page web, copie, conversion JPEG, nettoyage, suppression).
- `livephoto_id.py` : associe une vidéo Live Photo à sa photo.
- `Dockerfile`, `docker-entrypoint.sh`, `compose.yaml` : l'image et son lancement sur le NAS.

Lié depuis le projet [Homeadmin](https://github.com/xhumeau-sudo/Homeadmin).

## Fonctionnement sur le NAS Synology (DS220+)

L'iPhone se branche en USB sur le NAS, qui fait tourner l'application en permanence.
Page de pilotage : `http://IP-DU-NAS:8765` (mot de passe demandé).

**Aucun code sur le NAS** :
- à chaque push sur `main`, l'action GitHub « Image Docker » publie
  `ghcr.io/xhumeau-sudo/iphonetools:latest` (et `:VERSION`) ;
- sur le NAS, le conteneur `iphonetools-updater` (Watchtower) vérifie toutes les 5 minutes s'il
  y a une nouvelle image, la télécharge et relance l'app.

Mise en route (une seule fois) :
1. Dans File Station, créer `docker/iphonetools` avec un sous-dossier `data`, et y déposer
   `compose.yaml`.
2. Dans `compose.yaml`, mettre le mot de passe (`IPHONETOOLS_PASSWORD`) et le dossier des photos,
   par exemple `"/volume1/Photos/000 - Transfert Iphone:/photos"`.
3. Container Manager > Projet > Créer, chemin `docker/iphonetools`, compose existant.
4. Brancher l'iPhone sur le NAS, le déverrouiller, ouvrir la page, « Scanner l'iPhone », accepter
   « Faire confiance », scanner à nouveau. L'appairage est conservé dans `data/`.

Dans Docker, la destination est imposée (`IPHONETOOLS_FIXED_DEST=1`) : tout est copié dans le
dossier monté sur `/photos`, sans choix dans la page.

## Sécurités

- Un fichier n'est jamais écrasé. Chaque copie passe par un fichier `.part`, renommé seulement
  une fois la taille vérifiée : une copie interrompue ne laisse pas de fichier tronqué.
- Un album n'est marqué sauvegardé (🟢) que s'il a été copié **sans aucune erreur**.
- La suppression d'un album sur l'iPhone est refusée tant qu'il n'est pas marqué sauvegardé avec
  le même nombre de fichiers qu'aujourd'hui.
- Avant chaque suppression, la base Photos de l'iPhone (`Photos.sqlite`) est copiée dans
  `data/sauvegardes_photos_sqlite/` (les 5 dernières sont gardées).
- Une seule opération à la fois (scan, copie, conversion, nettoyage, suppression).

## Version

Le numéro de version est dans le fichier `VERSION` (format `MAJEUR.MINEUR.CORRECTIF`).
Il s'affiche à côté du titre de l'application et via `/version`.

## Variables reconnues

`IPHONETOOLS_FIXED_DEST`, `IPHONETOOLS_PORT`, `IPHONETOOLS_HOST`, `IPHONETOOLS_DEST`,
`IPHONETOOLS_ROOT` (racine autorisée pour les dossiers), `IPHONETOOLS_PASSWORD`,
`IPHONETOOLS_DATA` (dossier de `backup_log.json` et des sauvegardes de `Photos.sqlite`).

Hors Docker, `python server.py` lance aussi l'application en local (http://localhost:8765).
