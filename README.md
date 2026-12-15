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
La page de pilotage est accessible depuis n'importe quel navigateur de la maison :
`http://IP-DU-NAS:8765` (mot de passe demandé).

1. **Container Manager** : l'installer depuis le Centre de paquets.
2. **Fichiers** : télécharger ce dépôt (GitHub > Code > Download ZIP) et extraire son contenu
   avec File Station dans `/volume1/docker/iphonetools` (créer le dossier partagé `docker` s'il
   n'existe pas). Créer aussi le sous-dossier `docker/iphonetools/data` : Synology refuse de
   démarrer un conteneur dont un dossier monté n'existe pas.
3. **Réglages** : ouvrir `compose.yaml` et adapter :
   - `IPHONETOOLS_PASSWORD` : le mot de passe de la page ;
   - `./photos:/photos` : où arrivent les photos. Mettre plutôt le dossier partagé voulu, entre
     guillemets s'il contient des espaces, par exemple
     `"/volume1/Photos/000 - Transfert Iphone:/photos"` (ce dossier doit déjà exister) ;
   - `IPHONETOOLS_DEST` : le dossier proposé par défaut (`/photos` = le dossier ci-dessus).
4. **Lancement** : Container Manager > Projet > Créer, nom `iphonetools`, chemin
   `/volume1/docker/iphonetools`, « Utiliser le compose.yaml existant », puis Terminé.
   L'image est construite puis démarrée (quelques minutes la première fois). Elle redémarre
   toute seule avec le NAS ou en cas de plantage.
5. **Premier branchement** : brancher l'iPhone sur un port USB du NAS, le déverrouiller, ouvrir
   la page et cliquer sur « Scanner l'iPhone ». Accepter « Faire confiance » sur l'iPhone, puis
   scanner à nouveau. L'appairage est conservé dans `data/`.

**Mise à jour automatique depuis GitHub** : créer une fois dans DSM > Panneau de configuration >
Planificateur de tâches une tâche « Script défini par l'utilisateur », utilisateur `root`, toutes
les 5 minutes, avec la commande `sh /volume1/docker/iphonetools/maj_auto_nas.sh`. Le NAS télécharge
alors la branche `main` de ce dépôt et reconstruit l'app dès qu'elle change (journal dans
`data/maj_auto.log`). `compose.yaml` et `data/` ne sont jamais modifiés.

**Mise à jour manuelle** : remplacer les fichiers par ceux de la nouvelle version (sans toucher à `data/`
ni à vos réglages de `compose.yaml`), puis Projet > `iphonetools` > Action > Construire.
Le numéro de version affiché dans la page change.

Dans Docker, la destination est imposée (`IPHONETOOLS_FIXED_DEST=1`) : tout est copié dans le
dossier monté sur `/photos`, sans choix dans la page. Mettre `IPHONETOOLS_FIXED_DEST=0` pour le réactiver.

Variables reconnues : `IPHONETOOLS_FIXED_DEST`, `IPHONETOOLS_PORT`, `IPHONETOOLS_HOST`, `IPHONETOOLS_DEST`,
`IPHONETOOLS_ROOT` (racine autorisée pour les dossiers), `IPHONETOOLS_PASSWORD`,
`IPHONETOOLS_DATA` (dossier du journal `backup_log.json`).
