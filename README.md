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
