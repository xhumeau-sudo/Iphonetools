# Iphonetools

Outils pour copier, nettoyer et libérer de l'espace sur un iPhone depuis un PC Windows.

- `server.py` : application web locale (copie iPhone vers PC, nettoyage, suppression).
- `lancer_transfert.bat` : lance le serveur avec Python 3.13.
- `liberer_espace.py`, `livephoto_id.py` : utilitaires.
- `test_*.py` : scripts de test AFC.

Lié depuis le projet [Homeadmin](https://github.com/xhumeau-sudo/Homeadmin).

## Version

Le numéro de version est dans le fichier `VERSION` (format `MAJEUR.MINEUR.CORRECTIF`).
Il s'affiche à côté du titre de l'application et via `http://localhost:8765/version`.
À chaque nouvelle version : modifier `VERSION`, committer, puis créer un tag git `vX.Y.Z`.

## Toujours disponible (démarrage automatique)

L'application a besoin de l'iPhone branché en USB sur le PC, elle tourne donc sur le PC
(pas sur un hébergeur cloud).

- `installer_demarrage_auto.bat` : crée la tâche planifiée Windows « Copie iPhone » qui lance
  le serveur à chaque ouverture de session et le relance automatiquement s'il s'arrête.
- `desinstaller_demarrage_auto.bat` : supprime cette tâche.
- `service_continu.bat` : la boucle de relance (journal dans `server.log`).

L'application reste alors accessible en permanence sur http://localhost:8765.
Variables optionnelles : `IPHONETOOLS_PORT` (8765 par défaut), `IPHONETOOLS_HOST` (127.0.0.1 par défaut).

## Installation sur le NAS Synology (DS220+)

L'iPhone se branche en USB sur le NAS, qui fait tourner l'application en permanence.
Page de pilotage : `http://IP-DU-NAS:8765` (mot de passe demandé).

Même principe que les autres projets du NAS : **aucun code sur le NAS**.
- À chaque push sur `main`, l'action GitHub « Image Docker » publie
  `ghcr.io/xhumeau-sudo/iphonetools:latest` (et `:VERSION`).
- Sur le NAS, le conteneur `iphonetools-updater` (Watchtower) vérifie toutes les 5 minutes s'il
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

Variables reconnues : `IPHONETOOLS_FIXED_DEST`, `IPHONETOOLS_PORT`, `IPHONETOOLS_HOST`, `IPHONETOOLS_DEST`,
`IPHONETOOLS_ROOT` (racine autorisée pour les dossiers), `IPHONETOOLS_PASSWORD`,
`IPHONETOOLS_DATA` (dossier du journal `backup_log.json`).
