#!/usr/bin/env python3
"""
Serveur web local pour la copie iPhone -> PC
http://localhost:8765
"""

import re
import unicodedata
import asyncio
import sqlite3
import tempfile
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
import base64
import io
import hmac

try:  # Sélecteur de dossier natif (Windows) ; absent sur le NAS / dans Docker
    import tkinter as tk
    from tkinter import filedialog
    HAS_TK = os.name == "nt"
except ImportError:
    HAS_TK = False

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

# ---------------------------------------------------------------------------
# Version (fichier VERSION à la racine du dépôt)
# ---------------------------------------------------------------------------

def _read_version() -> str:
    try:
        return (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"

APP_VERSION = _read_version()

# ---------------------------------------------------------------------------
# Configuration (variables d'environnement, utiles sur le NAS)
# ---------------------------------------------------------------------------

# Dossier de destination proposé par défaut
DEFAULT_DEST = os.environ.get("IPHONETOOLS_DEST") or str(Path.home() / "Photos_iPhone")
# Si défini, les dossiers choisis doivent se trouver sous cette racine
DEST_ROOT = os.environ.get("IPHONETOOLS_ROOT") or None
# Si défini (NAS), la destination est imposée : DEFAULT_DEST, sans choix dans la page
FIXED_DEST = os.environ.get("IPHONETOOLS_FIXED_DEST", "").lower() in ("1", "true", "oui", "yes")
# Si défini, la page demande ce mot de passe (identifiant libre)
PASSWORD = os.environ.get("IPHONETOOLS_PASSWORD") or None


def _dest_allowed(path: str) -> bool:
    if not DEST_ROOT:
        return True
    try:
        Path(path).resolve().relative_to(Path(DEST_ROOT).resolve())
        return True
    except (ValueError, OSError):
        return False


def list_dirs(path: str) -> dict:
    """Liste les sous-dossiers de path (sélecteur de dossier dans la page)."""
    base = Path(path or DEST_ROOT or DEFAULT_DEST)
    if not base.is_dir() or not _dest_allowed(str(base)):
        base = Path(DEST_ROOT or "/")
    base = base.resolve()
    try:
        dirs = sorted((d.name for d in base.iterdir()
                       if d.is_dir() and not d.name.startswith((".", "@", "#"))),
                      key=str.lower)
    except OSError:
        dirs = []
    parent = str(base.parent) if base.parent != base and _dest_allowed(str(base.parent)) else None
    return {"path": str(base), "parent": parent, "dirs": dirs}

# ---------------------------------------------------------------------------
# Journal des sauvegardes (backup_log.json)
# ---------------------------------------------------------------------------

# IPHONETOOLS_DATA : dossier persistant (Docker) ; sinon à côté de server.py
DATA_DIR = Path(os.environ.get("IPHONETOOLS_DATA") or Path(__file__).parent)
BACKUP_LOG = DATA_DIR / "backup_log.json"
_blog_lock = threading.Lock()


def _norm_key(s: str) -> str:
    """Clé de comparaison : sans accents, minuscules, espaces normalisés."""
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s.lower()).strip()

_DATE_PREFIX = re.compile(r"^\d{4}[^-]*-\s*")

def _read_backup_file() -> dict:
    """Contenu brut de backup_log.json ({nom d'album: {count, date}})."""
    try:
        return json.loads(BACKUP_LOG.read_text(encoding="utf-8")) if BACKUP_LOG.exists() else {}
    except Exception:
        return {}


def _load_backup_log(aliases: bool = True) -> dict:
    """
    Journal indexé par clé normalisée. aliases=True indexe aussi le titre seul sans
    préfixe date ("2025 08 - Monastir" → "monastir"), utile pour l'affichage seulement.
    """
    result = {}
    for k, v in _read_backup_file().items():
        result[_norm_key(k)] = v
        if not aliases:
            continue
        title = _DATE_PREFIX.sub("", k).strip()
        if title and title != k:
            tk = _norm_key(title)
            if tk not in result:
                result[tk] = v
    return result


def _save_backup_entry(name: str, count: int):
    from datetime import date
    with _blog_lock:
        key = _norm_key(name)
        # Une seule entrée par album (les anciennes variantes du même nom sont retirées)
        log = {k: v for k, v in _read_backup_file().items() if _norm_key(k) != key}
        log[name] = {"count": count, "date": date.today().isoformat()}
        tmp = BACKUP_LOG.with_name(BACKUP_LOG.name + ".tmp")
        tmp.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, BACKUP_LOG)


# ---------------------------------------------------------------------------
# Etat global
# ---------------------------------------------------------------------------

state = {
    "phase":        "idle",   # idle | scanning | ready | copying | done | error
    "device":       None,
    "ios_version":  None,
    "albums":       [],       # [{name, pk, count, selected, done, errors, skipped}]
    "total_files":  0,
    "done_files":   0,
    "skipped_files": 0,
    "error_files":  0,
    "current_file": None,
    "destination":  DEFAULT_DEST,
    "log":          [],
    "error_msg":    None,
}

_lock = threading.Lock()


def log(msg: str):
    with _lock:
        state["log"].append(msg)
        if len(state["log"]) > 300:
            state["log"] = state["log"][-300:]
    print(msg)


# ---------------------------------------------------------------------------
# Photos.sqlite helpers
# ---------------------------------------------------------------------------

async def _open_db(afc: AfcService, tmp: Path) -> sqlite3.Connection:
    """Télécharge Photos.sqlite + WAL et retourne la connexion SQLite."""
    db_path = tmp / "Photos.sqlite"
    db_path.write_bytes(await afc.get_file_contents("/PhotoData/Photos.sqlite"))
    for ext in ("-wal", "-shm"):
        try:
            (tmp / f"Photos.sqlite{ext}").write_bytes(
                await afc.get_file_contents(f"/PhotoData/Photos.sqlite{ext}")
            )
        except Exception:
            pass
    return sqlite3.connect(str(db_path))


def _discover_join_table(conn):
    """
    Trouve la table album->assets (ex. Z_30ASSETS).
    Cherche une colonne Z_<n>ALBUMS et une Z_<n>ASSETS (pas KEYASSETS, etc.).
    """
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ):
        if not (name.startswith("Z_") and name.endswith("ASSETS")):
            continue
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
        albums_col = next((c for c in cols if re.fullmatch(r"Z_\d+ALBUMS", c)), None)
        assets_col = next((c for c in cols if re.fullmatch(r"Z_\d+ASSETS", c)), None)
        if albums_col and assets_col:
            return name, albums_col, assets_col
    return None, None, None


def _get_albums(conn) -> list:
    """Retourne [{name, pk, count, ...}] triés alphabétiquement, avec au moins 1 fichier DCIM."""
    jt, ac, asc = _discover_join_table(conn)
    if not jt:
        return []
    rows = conn.execute(f"""
        SELECT g.ZTITLE, g.Z_PK, COUNT(DISTINCT a.Z_PK)
        FROM  ZGENERICALBUM g
        JOIN  {jt}   j ON g.Z_PK = j.{ac}
        JOIN  ZASSET a ON a.Z_PK = j.{asc}
        WHERE g.ZTITLE IS NOT NULL
          AND g.ZTRASHEDSTATE = 0
          AND a.ZTRASHEDSTATE = 0
          AND a.ZDIRECTORY LIKE 'DCIM/%'
        GROUP BY g.Z_PK, g.ZTITLE
        ORDER BY g.ZTITLE
    """).fetchall()
    # Pseudo-album : photos rangées dans aucun album (sinon elles ne sont jamais copiées)
    orphans = conn.execute(f"""
        SELECT COUNT(*) FROM ZASSET a
        WHERE a.ZTRASHEDSTATE = 0 AND a.ZDIRECTORY LIKE 'DCIM/%'
          AND NOT EXISTS ({_IN_VISIBLE_ALBUM.format(jt=jt, ac=ac, asc=asc)})
    """).fetchone()[0]
    rows.append((NO_ALBUM_NAME, NO_ALBUM_PK, orphans))

    blog = _load_backup_log()
    result = []
    for r in rows:
        if r[2] <= 0:
            continue
        entry = blog.get(_norm_key(r[0]), {})
        result.append({
            "name":           r[0],
            "pk":             r[1],
            "count":          r[2],
            "selected":       True,
            "done":           0,
            "errors":         0,
            "skipped":        0,
            "backed_up":      bool(entry),
            "backed_up_count": entry.get("count"),
            "backed_up_date":  entry.get("date"),
        })
    return result


NO_ALBUM_NAME = "_Sans album"
NO_ALBUM_PK   = -1

# Sous-requête : l'asset a.Z_PK est-il dans un album listé par _get_albums ?
_IN_VISIBLE_ALBUM = """
    SELECT 1 FROM {jt} j2 JOIN ZGENERICALBUM g2 ON g2.Z_PK = j2.{ac}
    WHERE j2.{asc} = a.Z_PK AND g2.ZTITLE IS NOT NULL AND g2.ZTRASHEDSTATE = 0
"""

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_APPLE_EPOCH = 978307200  # 2001-01-01 en secondes Unix


def _target_name(disk_name: str, original: str | None) -> str:
    """Nom d'origine affiché dans Photos (ex. IMG_0691), avec l'extension réelle du fichier."""
    ext = Path(disk_name).suffix
    stem = Path(original).stem if original else ""
    stem = _BAD_CHARS.sub("_", stem).strip(" .")
    return (stem or Path(disk_name).stem) + ext


def _get_album_files(conn, jt, ac, asc, album_pk: int) -> list:
    """
    Retourne [{path, disk_name, name, sub}] pour un album, triés par date.
    name = nom d'origine (celui affiché dans l'app Photos) ; sub = sous-dossier
    (année-mois pour « Sans album », vide sinon).
    """
    if album_pk == NO_ALBUM_PK:
        where = f"NOT EXISTS ({_IN_VISIBLE_ALBUM.format(jt=jt, ac=ac, asc=asc)})"
        params = ()
    else:
        where = f"a.Z_PK IN (SELECT j.{asc} FROM {jt} j WHERE j.{ac} = ?)"
        params = (album_pk,)
    rows = conn.execute(f"""
        SELECT '/' || a.ZDIRECTORY || '/' || a.ZFILENAME, a.ZFILENAME,
               x.ZORIGINALFILENAME, a.ZDATECREATED, a.ZKINDSUBTYPE
        FROM  ZASSET a
        LEFT JOIN ZADDITIONALASSETATTRIBUTES x ON x.ZASSET = a.Z_PK
        WHERE {where}
          AND a.ZTRASHEDSTATE = 0
          AND a.ZDIRECTORY LIKE 'DCIM/%'
        ORDER BY a.ZDATECREATED, a.Z_PK
    """, params).fetchall()
    files = []
    for path, disk_name, original, created, subtype in rows:
        sub = ""
        if album_pk == NO_ALBUM_PK:
            sub = (datetime.fromtimestamp(created + _APPLE_EPOCH).strftime("%Y-%m")
                   if created else "date inconnue")
        files.append({"path": path, "disk_name": disk_name,
                      "name": _target_name(disk_name, original), "sub": sub,
                      # Live Photo : la vidéo est un 2e fichier IMG_xxxx.MOV à côté
                      "live_mov": _live_mov_path(path) if subtype == LIVE_PHOTO_SUBTYPE else None})
    return files


LIVE_PHOTO_SUBTYPE = 2


def _live_mov_path(photo_path: str) -> str:
    """/DCIM/111APPLE/IMG_1234.HEIC -> /DCIM/111APPLE/IMG_1234.MOV"""
    return photo_path.rsplit(".", 1)[0] + ".MOV"


async def _copy_live_mov(afc, f: dict, photo_dest: Path) -> str | None:
    """Copie la vidéo d'une Live Photo à côté de sa photo (même nom, .MOV). Retourne le nom copié."""
    if not f.get("live_mov"):
        return None
    try:
        size = (await afc.stat(f["live_mov"]))["st_size"]
    except Exception:
        return None          # vidéo absente sur l'iPhone
    if size == 0:
        return None          # déjà vidée
    mov_dest = photo_dest.with_suffix(".MOV")
    if mov_dest.exists() and mov_dest.stat().st_size == size:
        return None
    n = 2
    while mov_dest.exists():  # jamais d'écrasement
        mov_dest = photo_dest.with_name(f"{photo_dest.stem} ({n}).MOV"); n += 1
    await _download(afc, f["live_mov"], mov_dest, size)
    return mov_dest.name


def _numbered(name: str, n: int) -> str:
    """IMG_0691.HEIC -> IMG_0691 (2).HEIC"""
    if n == 1:
        return name
    p = Path(name)
    return f"{p.stem} ({n}){p.suffix}"


PART_SUFFIX = ".part"
_CHUNK = 4 * 1024 * 1024


async def _download(afc, src: str, dest: Path, size: int) -> int:
    """
    Copie src (iPhone) vers dest par morceaux de 4 Mo (une longue vidéo ne remplit pas
    la mémoire). On écrit dans « dest.part », on vérifie la taille, puis on renomme :
    une copie interrompue ne laisse jamais de fichier tronqué sous le nom final.
    """
    tmp = dest.with_name(dest.name + PART_SUFFIX)
    written = 0
    try:
        handle = await afc.fopen(src)
        try:
            with open(tmp, "wb") as out:
                while written < size:
                    chunk = await afc.fread(handle, min(_CHUNK, size - written))
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
        finally:
            await afc.fclose(handle)
        if written != size or tmp.stat().st_size != size:
            raise IOError(f"copie incomplete ({written} / {size} octets)")
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return written


def _remove_stale_parts(folder: Path):
    """Supprime les « .part » laissés par une copie interrompue brutalement (redémarrage)."""
    if folder.is_dir():
        for p in folder.rglob("*" + PART_SUFFIX):
            if p.is_file():
                p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------

async def _do_scan():
    with _lock:
        state["phase"]     = "scanning"
        state["log"]       = []
        state["albums"]    = []
        state["error_msg"] = None

    log("Connexion a l'iPhone...")
    try:
        lockdown = await create_using_usbmux()
    except Exception as e:
        with _lock:
            state["phase"]     = "error"
            state["error_msg"] = str(e)
        log(f"ERREUR connexion : {e}")
        return

    with _lock:
        state["device"]      = lockdown.display_name
        state["ios_version"] = lockdown.product_version
    log(f"Connecte : {lockdown.display_name}  (iOS {lockdown.product_version})")

    log("Lecture de Photos.sqlite...")
    try:
        afc = AfcService(lockdown)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            conn = await _open_db(afc, Path(tmp))
            albums = _get_albums(conn)
            conn.close()
    except Exception as e:
        with _lock:
            state["phase"]     = "error"
            state["error_msg"] = str(e)
        log(f"ERREUR lecture base : {e}")
        return

    with _lock:
        state["albums"]      = albums
        state["phase"]       = "ready"
        state["total_files"] = sum(a["count"] for a in albums)
    log(f"Scan termine : {len(albums)} albums, {state['total_files']} fichiers")


def _claim(phase: str):
    """Passe tout de suite dans la phase demandée, pour qu'une 2e demande soit refusée."""
    with _lock:
        state["phase"] = phase


def start_scan():
    _claim("scanning")
    def run():
        asyncio.run(_do_scan())
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------------------
# Copie
# ---------------------------------------------------------------------------

def _heic_file_to_jpeg(heic: Path) -> Path:
    """
    Remplace heic par un JPEG (qualité 95) du même nom. Garde les métadonnées
    (date, lieu, appareil, identifiant Live Photo) et le profil couleur.
    Le HEIC n'est supprimé qu'une fois le JPEG écrit et relu avec succès.
    """
    from PIL import Image
    from pillow_heif import register_heif_opener
    register_heif_opener()
    jpg = heic.with_suffix(".JPG")
    if jpg.exists():
        raise FileExistsError(f"{jpg.name} existe deja, HEIC conserve")
    tmp = jpg.with_name(jpg.name + ".part")
    with Image.open(heic) as im:
        exif = im.getexif()
        exif[0x0112] = 1   # pillow_heif a déjà appliqué la rotation
        im.convert("RGB").save(tmp, "JPEG", quality=95, exif=exif.tobytes(),
                               icc_profile=im.info.get("icc_profile"))
    with Image.open(tmp) as check:
        check.verify()
    tmp.rename(jpg)
    heic.unlink()
    return jpg


async def _do_copy(destination: str, selected_names: list, convert_jpeg: bool = False):
    dest = Path(destination)

    with _lock:
        state["phase"]        = "copying"
        state["done_files"]   = 0
        state["skipped_files"] = 0
        state["error_files"]  = 0
        state["current_file"] = None
        for a in state["albums"]:
            a["done"] = a["errors"] = a["skipped"] = 0
        selected = [a for a in state["albums"] if a["name"] in selected_names]
        state["total_files"]  = sum(a["count"] for a in selected)

    log(f"Copie vers : {destination}")
    log(f"Albums selectionnes : {len(selected)}")
    if convert_jpeg:
        log("Conversion JPEG : les photos HEIC sont remplacees par des JPEG")

    try:
        lockdown = await create_using_usbmux()
        afc = AfcService(lockdown)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            conn = await _open_db(afc, Path(tmp))
            jt, ac, asc = _discover_join_table(conn)
            if not jt:
                raise RuntimeError("Table de jointure introuvable dans Photos.sqlite")

            dest.mkdir(parents=True, exist_ok=True)

            for album in selected:
                log(f"\nAlbum : {album['name'].strip()}  ({album['count']} fichiers)")
                album_dest = dest / album["name"].strip()
                album_dest.mkdir(parents=True, exist_ok=True)
                _remove_stale_parts(album_dest)

                claimed = set()   # fichiers PC déjà attribués à une photo pendant cette copie
                files = _get_album_files(conn, jt, ac, asc, album["pk"])
                for f in files:
                    with _lock:
                        if _stop_copy:
                            state["phase"] = "done"
                            state["current_file"] = None
                            log("\nCopie interrompue.")
                            conn.close()
                            return
                        state["current_file"] = f["name"]
                    folder = album_dest / f["sub"] if f["sub"] else album_dest

                    try:
                        size = (await afc.stat(f["path"]))["st_size"]
                        folder.mkdir(parents=True, exist_ok=True)

                        # Choix du nom : nom d'origine, numéroté s'il est déjà pris par une
                        # AUTRE photo. Un fichier existant n'est jamais écrasé.
                        n, already = 1, False
                        while True:
                            dest_file = folder / _numbered(f["name"], n)
                            key = str(dest_file).lower()
                            if key not in claimed:
                                if not dest_file.exists():
                                    break
                                if dest_file.stat().st_size == size:
                                    already = True
                                    break
                            n += 1
                        claimed.add(key)
                        filename = dest_file.name

                        # Copie faite avant le passage aux noms d'origine : on renomme
                        # au lieu de re-télécharger.
                        legacy = folder / f["disk_name"]
                        convert = convert_jpeg and dest_file.suffix.upper() == ".HEIC"
                        if convert and not dest_file.exists() and dest_file.with_suffix(".JPG").exists():
                            with _lock:
                                state["skipped_files"] += 1
                                album["skipped"] += 1
                            log(f"  ~ {dest_file.with_suffix('.JPG').name}  (deja converti)")
                            convert = False
                        elif already:
                            with _lock:
                                state["skipped_files"] += 1
                                album["skipped"] += 1
                            log(f"  ~ {filename}  (deja present)")
                        elif (legacy != dest_file and str(legacy).lower() not in claimed
                                and legacy.exists() and legacy.stat().st_size == size):
                            legacy.rename(dest_file)
                            with _lock:
                                state["skipped_files"] += 1
                                album["skipped"] += 1
                            log(f"  ~ {f['disk_name']} renomme en {filename}")
                        else:
                            n_bytes = await _download(afc, f["path"], dest_file, size)
                            with _lock:
                                state["done_files"] += 1
                                album["done"] += 1
                            log(f"  + {filename}  ({n_bytes//1024} Ko)")

                        if convert and dest_file.exists():
                            jpg = await asyncio.to_thread(_heic_file_to_jpeg, dest_file)
                            log(f"    -> {jpg.name}  (converti en JPEG, HEIC supprime)")

                        mov = await _copy_live_mov(afc, f, dest_file)
                        if mov:
                            log(f"  + {mov}  (video Live Photo)")
                    except Exception as e:
                        filename = f["name"]
                        with _lock:
                            state["error_files"] += 1
                            album["errors"] += 1
                        log(f"  ! {filename}  erreur : {e}")

                # Marqué « sauvegardé » seulement si tout l'album est copié sans erreur :
                # c'est ce qui autorise ensuite sa suppression sur l'iPhone.
                if album["errors"]:
                    log(f"  Album NON marque sauvegarde : {album['errors']} erreur(s). "
                        "Relancez la copie avant de le supprimer.")
                else:
                    _save_backup_entry(album["name"], len(files))

            conn.close()

    except Exception as e:
        with _lock:
            state["phase"]     = "error"
            state["error_msg"] = str(e)
        log(f"ERREUR : {e}")
        return

    with _lock:
        state["phase"]        = "done"
        state["current_file"] = None
    log("\nCopie terminee !")


def start_copy(destination: str, selected_names: list, convert_jpeg: bool = False):
    global _stop_copy
    _stop_copy = False
    _claim("copying")
    def run():
        asyncio.run(_do_copy(destination, selected_names, convert_jpeg))
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------------------
# Vidéos Live Photo orphelines : la photo a été supprimée/vidée, sa vidéo .MOV
# est restée sur l'iPhone. On copie chaque vidéo à côté de sa photo sur le PC
# (association par l'identifiant Live Photo), on vérifie, puis on la vide.
# ---------------------------------------------------------------------------

LIVE_NO_PHOTO_DIR = "_Live Photos sans photo"


def _index_pc_photos(dest: Path) -> dict:
    """{identifiant Live Photo: [chemins des photos sur le PC]}"""
    from livephoto_id import photo_content_id, PHOTO_EXTS
    index = {}
    for p in dest.rglob("*"):
        if p.suffix.lower() in PHOTO_EXTS and p.is_file():
            cid = photo_content_id(p)
            if cid:
                index.setdefault(cid, []).append(p)
    return index


def _write_new(path: Path, data: bytes) -> Path | None:
    """Écrit data dans path (numéroté si un AUTRE fichier existe). None si déjà présent à l'identique."""
    n, cand = 2, path
    while cand.exists():
        if cand.stat().st_size == len(data):
            return None
        cand = path.with_name(f"{path.stem} ({n}){path.suffix}"); n += 1
    cand.parent.mkdir(parents=True, exist_ok=True)
    tmp = cand.with_name(cand.name + PART_SUFFIX)
    try:
        tmp.write_bytes(data)
        if tmp.stat().st_size != len(data):
            raise IOError(f"copie incomplete : {cand}")
        os.replace(tmp, cand)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return cand


def _regroup_orphan_movs(dest: Path, index: dict) -> int:
    """
    Les vidéos rangées dans « _Live Photos sans photo » dont la photo est maintenant
    trouvée sous dest sont déplacées à côté d'elle (copiées si la photo existe en
    plusieurs exemplaires). Retourne le nombre de vidéos rangées.
    """
    import shutil
    from livephoto_id import mov_content_id
    placed = 0
    for folder in [d for d in dest.rglob(LIVE_NO_PHOTO_DIR) if d.is_dir()]:
        for mov in list(folder.rglob("*")):
            if mov.suffix.upper() != ".MOV" or not mov.is_file():
                continue
            with _lock:
                state["current_file"] = mov.name
            data = mov.read_bytes()
            photos = index.get(mov_content_id(data) or "", [])
            if not photos:
                continue
            for ph in photos:
                _write_new(ph.with_suffix(".MOV"), data)   # vérifié, jamais d'écrasement
            mov.unlink()   # toutes les copies sont en place
            placed += 1
            log(f"  > {mov.name} range a cote de {photos[0].relative_to(dest)}")
        for d in sorted(folder.rglob("*"), reverse=True) + [folder]:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    return placed


async def _do_live_cleanup(destination: str):
    from livephoto_id import mov_content_id
    dest = Path(destination)
    with _lock:
        state.update(phase="copying", done_files=0, skipped_files=0, error_files=0,
                     total_files=0, current_file=None, error_msg=None)
    log("\n=== Videos Live Photo orphelines ===")
    log(f"Index des photos deja copiees dans {destination}...")
    try:
        index = await asyncio.to_thread(_index_pc_photos, dest)
        log(f"  {sum(len(v) for v in index.values())} Live Photos trouvees sur le PC")
        if not index:
            raise RuntimeError(f"Aucune photo trouvee dans {destination} : choisissez le dossier "
                               "qui contient les albums copies.")

        log(f"Rangement des videos deja dans « {LIVE_NO_PHOTO_DIR} »...")
        placed = await asyncio.to_thread(_regroup_orphan_movs, dest, index)
        log(f"  {placed} videos rangees a cote de leur photo")

        afc = AfcService(await create_using_usbmux())
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            conn = await _open_db(afc, Path(tmp))
            rows = conn.execute(
                "SELECT ZDIRECTORY, ZFILENAME, ZTRASHEDSTATE FROM ZASSET WHERE ZDIRECTORY LIKE 'DCIM/%'"
            ).fetchall()
            conn.close()
        assets   = {f"/{d}/{f}".upper() for d, f, _ in rows}
        # vidéo d'une photo encore visible : gérée par la copie normale, on n'y touche pas
        visible_stems = {f"/{d}/{f}".rsplit(".", 1)[0].upper() for d, f, t in rows if t == 0}

        log("Recherche des videos orphelines sur l'iPhone...")
        todo = []
        for sub in await afc.listdir("/DCIM"):
            if not sub.upper().endswith("APPLE"):
                continue
            for name in await afc.listdir(f"/DCIM/{sub}"):
                p = f"/DCIM/{sub}/{name}"
                if not name.upper().endswith(".MOV") or p.upper() in assets:
                    continue   # pas une vidéo Live Photo (une vraie vidéo est un asset à part)
                if p.rsplit(".", 1)[0].upper() in visible_stems:
                    continue
                st = await afc.stat(p)
                if st["st_size"] > 0:
                    todo.append((p, name, st))
        total_size = sum(st["st_size"] for _, _, st in todo)
        log(f"  {len(todo)} videos orphelines, {total_size / 1e9:.2f} Go")
        with _lock:
            state["total_files"] = len(todo)

        freed = 0
        for p, name, st in todo:
            with _lock:
                if _stop_copy:
                    state["phase"] = "done"; state["current_file"] = None
                    log("\nNettoyage interrompu.")
                    return
                state["current_file"] = name
            try:
                data = await afc.get_file_contents(p)
                if len(data) != st["st_size"]:
                    raise IOError("lecture incomplete")
                photos = index.get(mov_content_id(data) or "", [])
                if photos:
                    written = [_write_new(ph.with_suffix(".MOV"), data) for ph in photos]
                    where = f"a cote de {photos[0].relative_to(dest)}"
                else:
                    mt = st.get("st_mtime")
                    month = mt.strftime("%Y-%m") if isinstance(mt, datetime) else "date inconnue"
                    written = [_write_new(dest / LIVE_NO_PHOTO_DIR / month / name, data)]
                    where = f"dans {LIVE_NO_PHOTO_DIR}\\{month} (photo introuvable sur le PC)"
                # Copie vérifiée (ou déjà présente à l'identique) : on peut vider sur l'iPhone
                await afc.set_file_contents(p, b"")
                freed += len(data)
                with _lock:
                    state["done_files" if any(written) else "skipped_files"] += 1
                log(f"  + {name}  ({len(data)//1024} Ko) {where}")
            except Exception as e:
                with _lock:
                    state["error_files"] += 1
                log(f"  ! {name}  erreur : {e}  (laissee sur l'iPhone)")

        log(f"\nTermine : {freed / 1e9:.2f} Go liberes sur l'iPhone.")
    except Exception as e:
        with _lock:
            state["phase"] = "error"; state["error_msg"] = str(e)
        log(f"ERREUR : {e}")
        return
    with _lock:
        state["phase"] = "done"; state["current_file"] = None


# ---------------------------------------------------------------------------
# Conversion JPEG de toutes les photos HEIC déjà copiées sur le PC
# (y compris les albums qui ne sont plus sur l'iPhone). N'utilise pas l'iPhone.
# ---------------------------------------------------------------------------

def _do_convert_all(destination: str):
    from concurrent.futures import ThreadPoolExecutor, as_completed
    dest = Path(destination)
    with _lock:
        state.update(phase="copying", done_files=0, skipped_files=0, error_files=0,
                     total_files=0, current_file=None, error_msg=None)
    log(f"\n=== Conversion JPEG des HEIC de {destination} ===")
    try:
        heics = [p for p in dest.rglob("*") if p.suffix.lower() == ".heic" and p.is_file()]
        with _lock:
            state["total_files"] = len(heics)
        log(f"  {len(heics)} photos HEIC a convertir")
        workers = max(1, min(6, (os.cpu_count() or 2) - 1))
        with ThreadPoolExecutor(workers) as pool:
            futures = {pool.submit(_convert_one, p): p for p in heics}
            for fut in as_completed(futures):
                p = futures[fut]
                try:
                    jpg = fut.result()
                    with _lock:
                        state["done_files" if jpg else "skipped_files"] += 1
                        state["current_file"] = p.name
                    if jpg:
                        log(f"  + {p.relative_to(dest)} -> {jpg.name}")
                except Exception as e:
                    with _lock:
                        state["error_files"] += 1
                    log(f"  ! {p.relative_to(dest)}  erreur : {e}  (HEIC conserve)")
        log("\nConversion terminee." if not _stop_copy else "\nConversion interrompue.")
    except Exception as e:
        with _lock:
            state["phase"] = "error"; state["error_msg"] = str(e)
        log(f"ERREUR : {e}")
        return
    with _lock:
        state["phase"] = "done"; state["current_file"] = None


def _convert_one(p: Path):
    if _stop_copy:
        return None   # interrompu : les HEIC restants sont laissés tels quels
    return _heic_file_to_jpeg(p)


def start_convert_all(destination: str):
    global _stop_copy
    _stop_copy = False
    _claim("copying")
    threading.Thread(target=_do_convert_all, args=(destination,), daemon=True).start()


def start_live_cleanup(destination: str):
    global _stop_copy
    _stop_copy = False
    _claim("copying")
    threading.Thread(target=lambda: asyncio.run(_do_live_cleanup(destination)), daemon=True).start()


# ---------------------------------------------------------------------------
# Suppression d'album
# ---------------------------------------------------------------------------

delete_state = {
    "phase":       "idle",   # idle | running | done | error
    "album":       None,
    "total":       0,
    "done":        0,
    "freed_bytes": 0,
    "error":       None,
}
_del_lock    = threading.Lock()
_stop_copy   = False
_stop_delete = False


def _del_set(**kw):
    with _del_lock:
        for k, v in kw.items():
            delete_state[k] = v


SQLITE_BACKUP_DIR = "sauvegardes_photos_sqlite"
SQLITE_BACKUPS_KEPT = 5


def _backup_photos_db(tmp: Path) -> Path:
    """
    Garde une copie de Photos.sqlite (+ -wal, -shm) tel qu'il était sur l'iPhone, avant
    qu'on le modifie. Les SQLITE_BACKUPS_KEPT dernières copies sont conservées dans DATA_DIR.
    """
    import shutil
    root = DATA_DIR / SQLITE_BACKUP_DIR
    target = root / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target.mkdir(parents=True, exist_ok=True)
    for p in tmp.glob("Photos.sqlite*"):
        shutil.copy2(p, target / p.name)
    for old in sorted(d for d in root.iterdir() if d.is_dir())[:-SQLITE_BACKUPS_KEPT]:
        shutil.rmtree(old, ignore_errors=True)
    return target


def _check_backed_up(album_name: str, current_count: int) -> str | None:
    """Message d'erreur si l'album n'a pas été entièrement copié sans erreur, sinon None."""
    entry = _load_backup_log(aliases=False).get(_norm_key(album_name))
    if not entry:
        return (f"« {album_name.strip()} » n'a jamais été copié sans erreur : "
                "copiez-le avant de le supprimer.")
    if entry.get("count") != current_count:
        return (f"« {album_name.strip()} » : {current_count} fichiers sur l'iPhone, mais "
                f"{entry.get('count')} copiés le {entry.get('date')}. "
                "Relancez la copie avant de le supprimer.")
    return None


async def _do_delete_album(album_name: str):
    _del_set(phase="running", album=album_name, total=0, done=0, freed_bytes=0, error=None)

    try:
        lockdown = await create_using_usbmux()
        afc = AfcService(lockdown)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp = Path(tmp)
            db_path = tmp / "Photos.sqlite"
            conn = await _open_db(afc, tmp)
            jt, ac, asc = _discover_join_table(conn)
            if not jt:
                conn.close()
                _del_set(phase="error", error="Table de jointure introuvable dans Photos.sqlite")
                return

            asset_pks = []
            file_paths = []
            if album_name == NO_ALBUM_NAME:
                # Pseudo-album : photos rangées dans aucun album, pas d'album à marquer supprimé
                albums = []
                for afc_path, pk in conn.execute(f"""
                    SELECT '/' || a.ZDIRECTORY || '/' || a.ZFILENAME, a.Z_PK FROM ZASSET a
                    WHERE a.ZTRASHEDSTATE = 0 AND a.ZDIRECTORY LIKE 'DCIM/%'
                      AND NOT EXISTS ({_IN_VISIBLE_ALBUM.format(jt=jt, ac=ac, asc=asc)})
                """).fetchall():
                    file_paths.append(afc_path)
                    asset_pks.append(pk)
                current_count = len(asset_pks)
            else:
                # Nom exact, tel qu'affiché par le scan
                albums = conn.execute("""
                    SELECT Z_PK FROM ZGENERICALBUM
                    WHERE ZTITLE = ? AND ZTRASHEDSTATE = 0
                """, (album_name,)).fetchall()
                if len(albums) > 1:
                    conn.close()
                    _del_set(phase="error", error=f"Plusieurs albums s'appellent « {album_name.strip()} » "
                             "sur l'iPhone : supprimez-les depuis l'app Photos.")
                    return
                current_count = 0
                for (album_pk,) in albums:
                    current_count = conn.execute(f"""
                        SELECT COUNT(DISTINCT a.Z_PK)
                        FROM {jt} j JOIN ZASSET a ON a.Z_PK = j.{asc}
                        WHERE j.{ac} = ? AND a.ZTRASHEDSTATE = 0 AND a.ZDIRECTORY LIKE 'DCIM/%'
                    """, (album_pk,)).fetchone()[0]
                    rows = conn.execute(f"""
                        SELECT DISTINCT '/' || a.ZDIRECTORY || '/' || a.ZFILENAME, a.Z_PK
                        FROM {jt} j JOIN ZASSET a ON a.Z_PK = j.{asc}
                        WHERE j.{ac} = ? AND a.ZDIRECTORY LIKE 'DCIM/%'
                    """, (album_pk,)).fetchall()
                    for afc_path, pk in rows:
                        file_paths.append(afc_path)
                        asset_pks.append(pk)

            if not albums and not asset_pks:
                conn.close()
                _del_set(phase="error", error=f"Album « {album_name.strip()} » introuvable")
                return

            # Garde-fou : on ne supprime sur l'iPhone que ce qui a été copié sans erreur
            refusal = _check_backed_up(album_name, current_count)
            if refusal:
                conn.close()
                _del_set(phase="error", error=refusal)
                return

            _del_set(total=len(file_paths))

            # Copie de secours de la base Photos avant toute modification
            conn.close()
            saved = await asyncio.to_thread(_backup_photos_db, tmp)
            print(f"Photos.sqlite sauvegarde dans {saved}")
            conn = sqlite3.connect(str(db_path))

            # Étape 1 : modifie Photos.sqlite. Les triggers d'Apple appellent des fonctions
            # absentes ici : on les retire le temps des modifications, puis on les remet
            # à l'identique avant de renvoyer la base sur l'iPhone.
            triggers = conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
            ).fetchall()
            for tname, _ in triggers:
                conn.execute(f"DROP TRIGGER IF EXISTS [{tname}]")

            for (album_pk,) in albums:
                conn.execute(f"DELETE FROM {jt} WHERE {ac} = ?", (album_pk,))
                conn.execute("UPDATE ZGENERICALBUM SET ZTRASHEDSTATE=1 WHERE Z_PK=?", (album_pk,))

            if asset_pks:
                conn.execute(
                    f"UPDATE ZASSET SET ZTRASHEDSTATE=1 WHERE Z_PK IN ({','.join(['?']*len(asset_pks))})",
                    asset_pks,
                )

            for _, tsql in triggers:
                conn.execute(tsql)
            conn.commit()
            restored = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
            ).fetchone()[0]
            if restored != len(triggers):
                conn.close()
                raise RuntimeError(f"triggers non restaures ({restored}/{len(triggers)}), "
                                   "rien n'a ete modifie sur l'iPhone")
            # Fichiers encore visibles dans Photos : jamais vidés, même s'ils portent le
            # même nom qu'un fichier annexe d'une photo supprimée
            visible = {f"/{d}/{f}".upper() for d, f in conn.execute(
                "SELECT ZDIRECTORY, ZFILENAME FROM ZASSET WHERE ZTRASHEDSTATE = 0")}
            conn.close()

            await afc.set_file_contents("/PhotoData/Photos.sqlite", db_path.read_bytes())
            for ext in ("-wal", "-shm"):
                try:
                    await afc.rm(f"/PhotoData/Photos.sqlite{ext}")
                except Exception:
                    pass

            # Étape 2 : vide les fichiers physiques
            freed = 0
            for afc_path in file_paths:
                if _stop_delete:   # (pas sous _del_lock : _del_set le prend déjà)
                    _del_set(phase="done")
                    return
                # La photo + ses fichiers annexes : vidéo Live Photo (.MOV), retouches (.AAE)
                stem = afc_path.rsplit(".", 1)[0]
                for p in dict.fromkeys((afc_path, stem + ".MOV", stem + ".AAE")):
                    if p != afc_path and p.upper() in visible:
                        continue
                    try:
                        size = (await afc.stat(p))["st_size"]  # taille sans tout télécharger
                        if size:
                            await afc.set_file_contents(p, b"")
                            freed += size
                    except Exception:
                        pass
                with _del_lock:
                    delete_state["done"] += 1
                    delete_state["freed_bytes"] = freed

        _del_set(phase="done")

        # Met à jour la liste d'albums dans state
        with _lock:
            state["albums"] = [a for a in state["albums"] if a["name"] != album_name]
            state["total_files"] = sum(a["count"] for a in state["albums"])

    except Exception as e:
        _del_set(phase="error", error=str(e))

def start_delete(album_name: str):
    global _stop_delete
    _stop_delete = False
    _del_set(phase="running", album=album_name, total=0, done=0, freed_bytes=0, error=None)
    def run():
        asyncio.run(_do_delete_album(album_name))
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------------------
# Sélecteur de dossier natif Windows
# ---------------------------------------------------------------------------

_browse_lock = threading.Lock()


def browse_folder(initial: str = "") -> str | None:
    with _browse_lock:  # une seule fenêtre Tk à la fois (serveur multi-thread)
        return _browse_folder(initial)


def _browse_folder(initial: str) -> str | None:
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    folder = filedialog.askdirectory(
        title="Choisir le dossier de destination",
        initialdir=initial or str(Path.home()),
    )
    root.destroy()
    return folder or None


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Copie iPhone v__APP_VERSION__</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: #f0f2f5; min-height: 100vh; padding: 24px; color: #1a1a2e; }
.wrap { max-width: 760px; margin: 0 auto; }
.card { background: white; border-radius: 12px; padding: 24px;
        box-shadow: 0 2px 8px rgba(0,0,0,.08); margin-bottom: 20px; }
h1 { font-size: 22px; font-weight: 700; margin-bottom: 4px; }
.sub { color: #666; font-size: 14px; margin-bottom: 20px; }
label { display:block; font-weight:600; font-size:13px; color:#333; margin-bottom:6px; }
.row { display:flex; gap:10px; align-items:flex-end; flex-wrap:wrap; }
input[type=text] { flex:1; min-width:200px; border:1.5px solid #ddd; border-radius:8px;
                   padding:10px 14px; font-size:14px; outline:none; }
input[type=text]:focus { border-color:#0071e3; }
button { border:none; border-radius:8px; padding:10px 18px;
         font-size:13px; font-weight:600; cursor:pointer; }
.btn-blue { background:#0071e3; color:white; }
.btn-blue:hover { background:#005ec4; }
.btn-blue:disabled { background:#ccc; cursor:not-allowed; }
.btn-gray { background:#e8e8e8; color:#333; }
.btn-gray:hover { background:#d8d8d8; }

.badge { display:inline-block; padding:3px 10px; border-radius:20px; font-size:12px; font-weight:600; }
.badge-idle    { background:#e8e8e8; color:#555; }
.badge-scanning{ background:#fff3cd; color:#856404; }
.badge-ready   { background:#d4edda; color:#155724; }
.badge-copying { background:#d1ecf1; color:#0c5460; }
.badge-done    { background:#d4edda; color:#155724; }
.badge-error   { background:#f8d7da; color:#721c24; }

.progress-wrap { background:#f0f2f5; border-radius:20px; height:10px; margin:10px 0; overflow:hidden; }
.progress-bar  { height:100%; background:#0071e3; border-radius:20px; transition:width .4s; }
.stats { display:flex; gap:20px; font-size:13px; color:#555; }
.stat-val { font-weight:700; color:#1a1a2e; }
.cur-file { font-size:12px; color:#888; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }

table { width:100%; border-collapse:collapse; font-size:13px; }
th { text-align:left; padding:8px 12px; background:#f7f7f7;
     font-size:11px; text-transform:uppercase; color:#888; }
td { padding:8px 12px; border-top:1px solid #f0f0f0; vertical-align:middle; }
tr:hover td { background:#fafafa; }
.cb { width:16px; height:16px; cursor:pointer; }
.album-name { font-weight:500; }
.count-badge { background:#eee; border-radius:20px; padding:2px 8px; font-size:11px; }
.mini-wrap { display:flex; align-items:center; gap:8px; }
.mini-bar-bg { flex:1; background:#eee; border-radius:6px; height:6px; }
.mini-bar    { height:6px; background:#0071e3; border-radius:6px; transition:width .4s; }
.mini-bar.done { background:#28a745; }
.err-badge  { background:#f8d7da; color:#721c24; border-radius:4px; padding:1px 6px; font-size:11px; }
.skip-badge { background:#e8e8e8; color:#555; border-radius:4px; padding:1px 6px; font-size:11px; }
.btn-delete { background:none; border:none; cursor:pointer; color:#ccc; font-size:15px; padding:2px 6px; border-radius:4px; }
.btn-delete:hover { background:#f8d7da; color:#dc3545; }
.backup-picto { position:relative; cursor:default; font-size:13px; margin-right:4px; }
.backup-picto::after { content:attr(data-tip); display:none; position:absolute; left:20px; top:50%;
  transform:translateY(-50%); background:#222; color:#fff; padding:5px 10px; border-radius:6px;
  font-size:12px; white-space:nowrap; z-index:200; box-shadow:0 2px 8px rgba(0,0,0,.4); pointer-events:none; }
.backup-picto:hover::after { display:block; }

/* Modal confirmation */
.modal-overlay { display:none; position:fixed; inset:0; background:rgba(0,0,0,.4); z-index:100; align-items:center; justify-content:center; }
.modal-overlay.show { display:flex; }
.modal { background:#fff; border-radius:12px; padding:28px; max-width:400px; width:90%; box-shadow:0 8px 32px rgba(0,0,0,.2); }
.modal h3 { font-size:16px; margin-bottom:10px; }
.modal p { font-size:13px; color:#555; margin-bottom:20px; }
.modal-btns { display:flex; gap:10px; justify-content:flex-end; }

/* Panneau suppression */
.del-panel { background:#fff3cd; border:1px solid #ffc107; border-radius:8px; padding:16px; margin-bottom:20px; }
.del-panel h3 { font-size:14px; color:#856404; margin-bottom:8px; }
.del-panel .progress-wrap { background:#ffeaa7; }
.del-panel .progress-bar { background:#e67e00; }
.del-panel .stats { color:#856404; }

.log-box { background:#1a1a2e; color:#e0e0e0; border-radius:8px; padding:14px;
           height:200px; overflow-y:auto; font-size:12px; font-family:'Courier New',monospace; line-height:1.7; }
.ok   { color:#4cde80; }
.skip { color:#aaa; }
.err  { color:#ff6b6b; }
.info { color:#74c0fc; }
</style>
</head>
<body>
<div class="wrap">

<div class="card">
  <h1>Copie iPhone &#8594; PC <span class="badge badge-idle" title="Version de l'application">v__APP_VERSION__</span></h1>
  <p class="sub">Albums iOS avec leurs vrais noms</p>
  <label class="dest-choice">Dossier de destination</label>
  <div class="row">
    <input type="text" id="dest" class="dest-choice" placeholder="Dossier où copier les photos">
    <button class="btn-gray dest-choice" onclick="browseFolder()">📁 Parcourir…</button>
    <button class="btn-blue" id="btn-scan" onclick="startScan()">🔍 Scanner l'iPhone</button>
  </div>
  <div style="margin-top:12px">
    <button class="btn-gray" id="btn-live" onclick="startLiveCleanup()"
        title="Copie à côté de leur photo les vidéos Live Photo dont la photo a été supprimée, puis les vide sur l'iPhone">
      🎞 Vidéos Live Photo orphelines
    </button>
    <button class="btn-gray" id="btn-convert" onclick="startConvertAll()"
        title="Convertit en JPEG toutes les photos HEIC déjà copiées dans le dossier de destination (tous albums, même ceux qui ne sont plus sur l'iPhone). Le HEIC est supprimé.">
      🖼 Convertir les HEIC déjà copiés en JPEG
    </button>
  </div>
</div>

<div class="card">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
    <div style="display:flex;align-items:center;gap:10px">
      <span id="badge" class="badge badge-idle">En attente</span>
      <span class="cur-file" id="cur-file"></span>
    </div>
    <div id="device-info" style="display:none;text-align:right">
      <div style="font-weight:700;font-size:14px" id="device-name"></div>
      <div style="font-size:12px;color:#888" id="device-ios"></div>
    </div>
  </div>
  <div class="progress-wrap">
    <div class="progress-bar" id="progress-bar" style="width:0%"></div>
  </div>
  <div class="stats">
    <div><span class="stat-val" id="st-done">0</span> copiés</div>
    <div><span class="stat-val" id="st-skip">0</span> ignorés</div>
    <div><span class="stat-val" id="st-err">0</span> erreurs</div>
    <div><span class="stat-val" id="st-total">0</span> total</div>
  </div>
  <div id="err-msg" style="color:#dc3545;font-size:13px;margin-top:8px;display:none"></div>
  <div style="margin-top:10px;display:none" id="btn-stop-wrap">
    <button onclick="stopOperation()"
      style="background:#dc3545;color:#fff;border:none;border-radius:6px;padding:7px 18px;font-size:13px;cursor:pointer;font-weight:600">
      ⏹ Interrompre
    </button>
  </div>
</div>

<!-- Sélecteur de dossier (NAS) -->
<div class="modal-overlay" id="dir-modal">
  <div class="modal" style="max-width:480px">
    <h3>Choisir le dossier</h3>
    <p id="dir-path" style="font-size:13px;color:#555;word-break:break-all;margin:8px 0"></p>
    <div id="dir-list" style="max-height:300px;overflow:auto;border:1px solid #eee;border-radius:8px;margin-bottom:10px"></div>
    <div class="row" style="margin-bottom:12px">
      <input type="text" id="dir-new" placeholder="Nouveau sous-dossier (facultatif)">
    </div>
    <div class="modal-btns">
      <button class="btn-gray" onclick="closeDirModal()">Annuler</button>
      <button class="btn-blue" onclick="chooseDir()">Choisir ce dossier</button>
    </div>
  </div>
</div>

<!-- Modal confirmation suppression -->
<div class="modal-overlay" id="del-modal">
  <div class="modal">
    <h3>Supprimer l'album ?</h3>
    <p id="del-modal-msg" style="white-space:pre-line"></p>
    <div class="modal-btns">
      <button class="btn-gray" onclick="closeDelModal()">Annuler</button>
      <button class="btn-blue" id="del-confirm-btn" style="background:#dc3545" onclick="confirmDelete()">Supprimer</button>
    </div>
  </div>
</div>

<!-- Panneau progression suppression -->
<div class="del-panel" id="del-panel" style="display:none">
  <h3>Suppression en cours : <span id="del-album-name"></span></h3>
  <div class="progress-wrap" style="margin:8px 0">
    <div class="progress-bar" id="del-progress-bar" style="width:0%"></div>
  </div>
  <div class="stats">
    <span id="del-done">0</span> / <span id="del-total">0</span> fichiers
    &nbsp;—&nbsp; <span id="del-freed">0</span> Mo libérés
  </div>
  <div id="del-error" style="color:#dc3545;font-size:13px;margin-top:6px;display:none;white-space:pre-line"></div>
  <button id="btn-stop-del" onclick="stopOperation()"
    style="margin-top:8px;background:#856404;color:#fff;border:none;border-radius:6px;padding:6px 16px;font-size:13px;cursor:pointer;font-weight:600">
    ⏹ Interrompre
  </button>
  <button id="btn-close-del" class="btn-gray" onclick="closeDelPanel()" style="margin-top:8px;display:none">Fermer</button>
</div>

<div class="card" id="albums-card" style="display:none">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
    <h2 style="font-size:15px">Albums</h2>
    <div style="display:flex;gap:8px">
      <button class="btn-delete" id="btn-del-sel" onclick="deleteSelected()"
          disabled style="border:1px solid #dc3545;color:#dc3545;padding:6px 14px;border-radius:6px;font-size:13px;cursor:pointer">
        🗑 Supprimer la sélection
      </button>
      <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer;margin:0"
          title="Les photos HEIC sont converties en JPEG (qualité 95, infos conservées) et le HEIC est supprimé. Coché + relancer la copie = convertit aussi les HEIC déjà copiés.">
        <input type="checkbox" id="cb-jpeg" style="width:16px;height:16px"
            onchange="localStorage.setItem('iphone_jpeg', this.checked ? '1' : '')">
        Conversion JPEG
      </label>
      <button class="btn-blue" id="btn-copy" onclick="startCopy()" disabled>▶ Copier</button>
    </div>
  </div>
  <span id="sel-count" style="font-size:13px;color:#666;display:block;margin-bottom:10px"></span>
  <table>
    <thead><tr>
      <th style="width:32px"><input type="checkbox" class="cb" id="cb-all" checked
          onchange="selectAll(this.checked)" title="Tout sélectionner / désélectionner"></th>
      <th>Album</th><th>Fichiers</th><th>Progression</th><th style="width:40px">Suppr.</th>
    </tr></thead>
    <tbody id="albums-tbody"></tbody>
  </table>
</div>

<div class="card">
  <h2 style="font-size:15px;margin-bottom:10px">Journal</h2>
  <div class="log-box" id="log-box"></div>
</div>

</div>
<script>
let lastPhase = 'idle';
let lastLogLen = 0;
let albums = [];

function selectAll(val) {
  albums.forEach(a => a.selected = val);
  pushSelection();
}

function toggleAlbumAt(i) {
  const a = albums[i];
  if (a) { a.selected = !a.selected; pushSelection(); }
}

// POST d'une action ; si le serveur refuse (déjà occupé…), affiche la raison et réactive les boutons
function postAction(url, body, btnIds) {
  const opts = {method:'POST'};
  if (body !== undefined) {
    opts.headers = {'Content-Type':'application/json'};
    opts.body = JSON.stringify(body);
  }
  return fetch(url, opts).then(r => {
    if (r.ok) return;
    return r.text().then(t => {
      alert(t || ('Erreur ' + r.status));
      (btnIds || []).forEach(id => document.getElementById(id).disabled = false);
    });
  }).catch(() => {});
}

function pushSelection() {
  const sel   = albums.filter(a => a.selected).length;
  const total = albums.reduce((s, a) => s + (a.selected ? a.count : 0), 0);
  document.getElementById('sel-count').textContent =
    sel + ' album(s) sélectionné(s) — ' + total + ' fichier(s)';
  document.getElementById('btn-copy').disabled    = (sel === 0);
  document.getElementById('btn-del-sel').disabled = (sel === 0);
  const cbAll = document.getElementById('cb-all');
  if (cbAll) {
    cbAll.checked       = (sel === albums.length);
    cbAll.indeterminate = (sel > 0 && sel < albums.length);
  }
  renderAlbums();
}

const NATIVE_BROWSE = __NATIVE_BROWSE__;
let dirCurrent = '';

function openDir(path) {
  fetch('/dirs?path=' + encodeURIComponent(path || '')).then(r => r.json()).then(d => {
    dirCurrent = d.path;
    document.getElementById('dir-path').textContent = d.path;
    let html = '';
    if (d.parent) html += '<div class="dir-item" data-p="' + esc(d.parent) + '">⬆️ ..</div>';
    for (const n of d.dirs)
      html += '<div class="dir-item" data-p="' + esc(d.path.replace(/\/$/, '') + '/' + n) + '">📁 ' + esc(n) + '</div>';
    if (!d.dirs.length) html += '<div style="padding:8px 12px;color:#999;font-size:13px">Aucun sous-dossier</div>';
    const list = document.getElementById('dir-list');
    list.innerHTML = html;
    list.querySelectorAll('.dir-item').forEach(el => {
      el.style.cssText = 'padding:8px 12px;cursor:pointer;font-size:14px;border-bottom:1px solid #f4f4f4';
      el.onclick = () => openDir(el.dataset.p);
    });
  });
}

function closeDirModal() { document.getElementById('dir-modal').classList.remove('show'); }

function chooseDir() {
  const extra = document.getElementById('dir-new').value.trim().replace(/[\/\\]/g, '_');
  const path = extra ? dirCurrent.replace(/\/$/, '') + '/' + extra : dirCurrent;
  document.getElementById('dest').value = path;
  localStorage.setItem('iphone_dest', path);
  document.getElementById('dir-new').value = '';
  closeDirModal();
}

function browseFolder() {
  const current = document.getElementById('dest').value.trim();
  if (!NATIVE_BROWSE) {
    document.getElementById('dir-modal').classList.add('show');
    openDir(current);
    return;
  }
  fetch('/browse', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({initial: current})})
  .then(r => r.json()).then(d => {
    if (d.path) {
      document.getElementById('dest').value = d.path;
      localStorage.setItem('iphone_dest', d.path);
    }
  });
}

function startScan() {
  const dest = document.getElementById('dest').value.trim();
  if (!dest) { alert("Entrez un dossier de destination d'abord."); return; }
  document.getElementById('btn-scan').disabled = true;
  postAction('/scan', undefined, ['btn-scan']);
}

function startLiveCleanup() {
  const dest = document.getElementById('dest').value.trim();
  if (!dest) { alert("Choisissez d'abord le dossier où sont les photos copiées."); return; }
  if (!confirm("Vidéos Live Photo orphelines\n\nChaque vidéo dont la photo a été supprimée de l'iPhone va être :\n"
      + " 1. copiée sur le PC à côté de sa photo dans :\n    " + dest + "\n"
      + " 2. vérifiée, puis vidée sur l'iPhone pour libérer la place.\n\nContinuer ?")) return;
  document.getElementById('btn-live').disabled = true;
  document.getElementById('btn-scan').disabled = true;
  postAction('/live-cleanup', {destination: dest}, ['btn-live', 'btn-scan']);
}

function startConvertAll() {
  const dest = document.getElementById('dest').value.trim();
  if (!dest) { alert("Choisissez d'abord le dossier où sont les photos copiées."); return; }
  if (!confirm("Convertir en JPEG toutes les photos HEIC de :\n    " + dest + "\n(tous les sous-dossiers)\n\n"
      + "Chaque HEIC est remplacé par un JPEG du même nom (qualité 95, date et infos conservées).\n"
      + "Le HEIC est supprimé : c'est définitif.\n\nContinuer ?")) return;
  document.getElementById('btn-convert').disabled = true;
  postAction('/convert-all', {destination: dest}, ['btn-convert']);
}

function startCopy() {
  const dest = document.getElementById('dest').value.trim();
  if (!dest) { alert("Choisissez un dossier de destination."); return; }
  const selected = albums.filter(a => a.selected).map(a => a.name);
  if (!selected.length) { alert("Sélectionnez au moins un album."); return; }
  document.getElementById('btn-copy').disabled = true;
  document.getElementById('btn-scan').disabled = true;
  postAction('/copy', {destination: dest, selected,
                       convert_jpeg: document.getElementById('cb-jpeg').checked},
             ['btn-copy', 'btn-scan']);
}

function updateUI(s) {
  const labels = {
    idle:'En attente', scanning:'Scan en cours…', ready:'Prêt',
    copying:'Copie en cours…', done:'Terminé ✓', error:'Erreur'
  };
  const badge = document.getElementById('badge');
  badge.textContent = labels[s.phase] || s.phase;
  badge.className = 'badge badge-' + s.phase;

  if (s.device) {
    document.getElementById('device-info').style.display = 'block';
    document.getElementById('device-name').textContent = s.device;
    document.getElementById('device-ios').textContent  = 'iOS ' + s.ios_version;
  }

  const processed = s.done_files + s.skipped_files + s.error_files;
  const pct = s.total_files > 0 ? Math.round(100 * processed / s.total_files) : 0;
  document.getElementById('progress-bar').style.width = pct + '%';
  document.getElementById('st-done').textContent  = s.done_files;
  document.getElementById('st-skip').textContent  = s.skipped_files;
  document.getElementById('st-err').textContent   = s.error_files;
  document.getElementById('st-total').textContent = s.total_files;
  document.getElementById('cur-file').textContent = s.current_file || '';

  const errDiv = document.getElementById('err-msg');
  errDiv.style.display = s.error_msg ? 'block' : 'none';
  if (s.error_msg) errDiv.textContent = s.error_msg;

  if (s.albums && s.albums.length > 0) {
    if (lastPhase !== 'ready' && s.phase === 'ready') {
      albums = s.albums.map(a => ({...a, selected: true}))
                       .sort((a, b) => a.name.localeCompare(b.name, 'fr', {sensitivity:'base'}));
      pushSelection();
    } else {
      s.albums.forEach(sa => {
        const la = albums.find(a => a.name === sa.name);
        if (la) { la.done = sa.done; la.errors = sa.errors; la.skipped = sa.skipped;
                  la.backed_up = sa.backed_up; la.backed_up_count = sa.backed_up_count; la.backed_up_date = sa.backed_up_date; }
      });
      renderAlbums();
    }
    document.getElementById('albums-card').style.display = 'block';
  }

  document.getElementById('btn-live').disabled = (s.phase === 'copying' || s.phase === 'scanning');
  document.getElementById('btn-convert').disabled = (s.phase === 'copying' || s.phase === 'scanning');
  if (s.phase === 'ready' || s.phase === 'done' || s.phase === 'error') {
    document.getElementById('btn-scan').disabled = false;
  }
  if (s.phase === 'done' || s.phase === 'error') {
    const hasSel = albums.filter(a => a.selected).length > 0;
    document.getElementById('btn-copy').disabled    = !hasSel;
    document.getElementById('btn-del-sel').disabled = !hasSel;
  }

  if (s.log.length !== lastLogLen) {
    lastLogLen = s.log.length;
    const box = document.getElementById('log-box');
    box.innerHTML = s.log.slice(-150).map(line => {
      let cls = 'info';
      if (line.startsWith('  +')) cls = 'ok';
      else if (line.startsWith('  ~')) cls = 'skip';
      else if (line.startsWith('  !') || line.includes('ERREUR')) cls = 'err';
      return `<div class="${cls}">${esc(line)}</div>`;
    }).join('');
    box.scrollTop = box.scrollHeight;
  }
  // Bouton Stop copie + verrouillage des cases à cocher
  const copying = (s.phase === 'copying' || s.phase === 'scanning');
  document.getElementById('btn-stop-wrap').style.display = copying ? 'block' : 'none';
  document.querySelectorAll('.cb').forEach(cb => cb.disabled = copying);

  lastPhase = s.phase;
}

function stopOperation() {
  fetch('/stop', {method: 'POST'}).catch(() => {});
}

function renderAlbums() {
  document.getElementById('albums-tbody').innerHTML = albums.map((a, i) => {
    const pct    = a.count > 0 ? Math.round(100 * (a.done + a.skipped) / a.count) : 0;
    const isDone = pct >= 100;
    const prog   = (a.done + a.skipped + a.errors > 0) ? `
      <div class="mini-wrap">
        <div class="mini-bar-bg"><div class="mini-bar ${isDone?'done':''}" style="width:${pct}%"></div></div>
        ${a.errors  ? `<span class="err-badge">${a.errors} err</span>`   : ''}
        ${a.skipped ? `<span class="skip-badge">${a.skipped} ign.</span>` : ''}
      </div>` : '';
    const safeName = esc(a.name);
    let picto = '';
    if (a.backed_up) {
      const diff = a.count - a.backed_up_count;
      if (diff === 0) {
        picto = `<span class="backup-picto" data-tip="✓ Sauvegardé le ${a.backed_up_date} — ${a.backed_up_count} fichiers">🟢</span>`;
      } else {
        const sign = diff > 0 ? `+${diff}` : `${diff}`;
        picto = `<span class="backup-picto" data-tip="⚠ Sauvegardé le ${a.backed_up_date} — ${a.backed_up_count} fichiers sauvegardés, ${a.count} actuels (${sign})">🟠</span>`;
      }
    }
    // Les albums sont désignés par leur position : un nom avec apostrophe ou guillemets
    // (« L'été ») ne casse plus le clic.
    return `<tr onclick="toggleAlbumAt(${i})" style="cursor:pointer">
      <td><input type="checkbox" class="cb" ${a.selected?'checked':''}
          onclick="event.stopPropagation();toggleAlbumAt(${i})"></td>
      <td class="album-name">${picto}${safeName.trim()}</td>
      <td><span class="count-badge">${a.count}</span></td>
      <td>${prog}</td>
      <td><button class="btn-delete" onclick="event.stopPropagation();deleteAlbumAt(${i})">🗑</button></td>
    </tr>`;
  }).join('');
}

function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
                  .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

document.getElementById('cb-jpeg').checked = !!localStorage.getItem('iphone_jpeg');
const saved = localStorage.getItem('iphone_dest');
const FIXED_DEST = __FIXED_DEST__;
document.getElementById('dest').value = FIXED_DEST ? __DEFAULT_DEST__ : (saved || __DEFAULT_DEST__);
if (FIXED_DEST) document.querySelectorAll('.dest-choice').forEach(el => el.style.display = 'none');
document.getElementById('dest').addEventListener('input', e =>
  localStorage.setItem('iphone_dest', e.target.value));

setInterval(() => fetch('/state').then(r => r.json()).then(updateUI), 1500);
fetch('/state').then(r => r.json()).then(updateUI);

// ---- Suppression d'album ----
let _delQueue = [];   // liste de {name, count} à supprimer
let _delErrors = [];  // albums refusés ou en erreur, affichés à la fin
const DEL_NOTE = "\n\nSeuls les albums déjà copiés sans erreur (🟢) peuvent être supprimés. "
  + "Une photo qui est aussi dans un autre album disparaît aussi de cet album sur l'iPhone.";

function deleteAlbumAt(i) {
  const a = albums[i];
  if (!a) return;
  const name = a.name, count = a.count;
  _delQueue = [{name, count}];
  const msg = `Supprimer "${name.trim()}" et ses ${count} fichiers ? Cette action est irréversible.` + DEL_NOTE;
  document.getElementById('del-modal-msg').textContent = msg;
  document.getElementById('del-modal').style.display = 'flex';
}

function deleteSelected() {
  const sel = albums.filter(a => a.selected);
  if (!sel.length) return;
  _delQueue = sel.map(a => ({name: a.name, count: a.count}));
  const totalFiles = sel.reduce((s, a) => s + a.count, 0);
  const msg = `Supprimer ${sel.length} album(s) et leurs ${totalFiles} fichiers ? Cette action est irréversible.` + DEL_NOTE;
  document.getElementById('del-modal-msg').textContent = msg;
  document.getElementById('del-modal').style.display = 'flex';
}

function closeDelModal() {
  document.getElementById('del-modal').style.display = 'none';
  _delQueue = [];
}

function confirmDelete() {
  if (!_delQueue.length) return;
  document.getElementById('del-modal').style.display = 'none';
  _delErrors = [];
  document.getElementById('del-error').style.display = 'none';
  document.getElementById('btn-close-del').style.display = 'none';
  _runNextDelete();
}

function _showDelError(name, msg) {
  _delErrors.push(msg || ('Erreur sur ' + name));
  const box = document.getElementById('del-error');
  box.textContent = _delErrors.join('\n');
  box.style.display = 'block';
}

function closeDelPanel() {
  document.getElementById('del-panel').style.display = 'none';
}

function _runNextDelete() {
  if (!_delQueue.length) {
    // Tout terminé : rescan iPhone pour rafraîchir la liste. En cas de refus ou
    // d'erreur, le panneau reste affiché avec les messages.
    if (_delErrors.length) {
      document.getElementById('del-album-name').textContent = 'terminée avec des albums non supprimés';
      document.getElementById('btn-stop-del').style.display = 'none';
      document.getElementById('btn-close-del').style.display = 'inline-block';
    } else {
      closeDelPanel();
    }
    fetch('/scan', {method: 'POST'}).catch(() => {});
    return;
  }
  const {name, count} = _delQueue.shift();
  const panel = document.getElementById('del-panel');
  panel.style.display = 'block';
  const remaining = _delQueue.length;
  document.getElementById('del-album-name').textContent =
    name + (remaining ? ` (encore ${remaining} après)` : '');
  document.getElementById('del-done').textContent    = '0';
  document.getElementById('del-total').textContent   = count;
  document.getElementById('del-freed').textContent   = '0';
  document.getElementById('del-progress-bar').style.width = '0%';

  fetch('/delete-album', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({album: name})
  }).then(r => {
    if (r.ok) { pollDeleteState(); return; }
    return r.text().then(t => { _showDelError(name, t); _runNextDelete(); });
  }).catch(() => { _showDelError(name, 'Serveur injoignable'); _runNextDelete(); });
}

function pollDeleteState() {
  fetch('/delete-state').then(r => r.json()).then(s => {
    const done  = s.done  || 0;
    const total = s.total || 0;
    const freed = s.freed_bytes || 0;
    const pct   = total > 0 ? Math.round(100 * done / total) : 0;

    document.getElementById('del-done').textContent  = done;
    document.getElementById('del-total').textContent = total;
    document.getElementById('del-freed').textContent = (freed / (1024*1024)).toFixed(1);
    document.getElementById('del-progress-bar').style.width = pct + '%';

    if (s.phase === 'error') _showDelError(s.album, s.error);

    // Verrouille les cases pendant la suppression
    document.querySelectorAll('.cb').forEach(cb => cb.disabled = (s.phase === 'running'));
    document.getElementById('btn-stop-del').style.display = s.phase === 'running' ? 'inline-block' : 'none';

    if (s.phase === 'done' || s.phase === 'error') {
      _runNextDelete();  // album suivant ou rescan final
    } else {
      setTimeout(pollDeleteState, 800);
    }
  });
}
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Serveur HTTP
# ---------------------------------------------------------------------------

def _busy_reason(action: str) -> str | None:
    """
    Une seule opération à la fois : copie, scan, conversion, nettoyage et suppression
    utilisent tous l'iPhone ou le dossier des photos. Message d'erreur si occupé, sinon None.
    """
    with _del_lock:
        deleting = delete_state["phase"] == "running"
    with _lock:
        phase = state["phase"]
    if deleting:
        # Le rescan lancé par la page à la fin d'une suppression arrive après « done »
        return "Une suppression est en cours, attendez qu'elle se termine."
    if phase == "scanning":
        return "Un scan de l'iPhone est en cours, attendez qu'il se termine."
    if phase == "copying":
        return "Une opération est en cours (copie, conversion ou nettoyage), attendez qu'elle se termine."
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n)) if n else {}

    def _authorized(self) -> bool:
        """Mot de passe facultatif (IPHONETOOLS_PASSWORD), en authentification HTTP Basic."""
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode("utf-8").partition(":")
            except Exception:
                pw = ""
            if hmac.compare_digest(pw.encode(), PASSWORD.encode()):
                return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Copie iPhone", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        # /version reste accessible sans mot de passe : utilisé par le contrôle de santé Docker
        if p != "/version" and not self._authorized():
            return
        if p in ("/", "/index.html"):
            page = (HTML.replace("__APP_VERSION__", APP_VERSION)
                        .replace("__NATIVE_BROWSE__", "true" if HAS_TK else "false")
                        .replace("__FIXED_DEST__", "true" if FIXED_DEST else "false")
                        .replace("__DEFAULT_DEST__", json.dumps(DEFAULT_DEST)))
            self._send(200, "text/html; charset=utf-8", page.encode())
        elif p == "/dirs":
            from urllib.parse import parse_qs
            path = parse_qs(u.query).get("path", [""])[0]
            self._send(200, "application/json",
                       json.dumps(list_dirs(path), ensure_ascii=False).encode())
        elif p == "/version":
            self._send(200, "application/json",
                       json.dumps({"version": APP_VERSION}).encode())
        elif p == "/state":
            with _lock:
                body = json.dumps(state, ensure_ascii=False).encode()
            self._send(200, "application/json", body)
        elif p == "/delete-state":
            with _del_lock:
                body = json.dumps(delete_state, ensure_ascii=False).encode()
            self._send(200, "application/json", body)
        else:
            self._send(404, "text/plain", b"Not found")

    def do_POST(self):
        if not self._authorized():
            return
        p = urlparse(self.path).path
        if p in ("/copy", "/convert-all", "/live-cleanup"):
            n = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(n) if n else b""
            self.rfile = io.BytesIO(raw)  # relu ensuite par _read_json()
            dest = (json.loads(raw) if raw else {}).get("destination")
            if dest and not _dest_allowed(dest):
                self._send(400, "text/plain; charset=utf-8",
                           f"Dossier interdit : choisissez un dossier sous {DEST_ROOT}".encode())
                return
        if p in ("/scan", "/copy", "/convert-all", "/live-cleanup", "/delete-album"):
            busy = _busy_reason(p)
            if busy:
                self._send(409, "text/plain; charset=utf-8", busy.encode()); return
        if p == "/scan":
            start_scan()
            self._send(200, "application/json", b'{"ok":true}')
        elif p == "/browse":
            body = self._read_json()
            folder = browse_folder(body.get("initial", "")) if HAS_TK else None
            self._send(200, "application/json",
                       json.dumps({"path": folder}).encode())
        elif p == "/copy":
            body = self._read_json()
            with _lock:
                dest = DEFAULT_DEST if FIXED_DEST else body.get("destination", state["destination"])
                state["destination"] = dest
            start_copy(dest, body.get("selected", []), bool(body.get("convert_jpeg")))
            self._send(200, "application/json", b'{"ok":true}')
        elif p == "/convert-all":
            body = self._read_json()
            with _lock:
                dest = DEFAULT_DEST if FIXED_DEST else body.get("destination", state["destination"])
            start_convert_all(dest)
            self._send(200, "application/json", b'{"ok":true}')
        elif p == "/live-cleanup":
            body = self._read_json()
            with _lock:
                dest = DEFAULT_DEST if FIXED_DEST else body.get("destination", state["destination"])
                state["destination"] = dest
            start_live_cleanup(dest)
            self._send(200, "application/json", b'{"ok":true}')
        elif p == "/stop":
            global _stop_copy, _stop_delete
            _stop_copy = _stop_delete = True
            self._send(200, "application/json", b'{"ok":true}')
        elif p == "/delete-album":
            body = self._read_json()
            start_delete(body["album"])
            self._send(200, "application/json", b'{"ok":true}')
        else:
            self._send(404, "text/plain", b"Not found")


def main():
    import sys
    import webbrowser
    port   = int(os.environ.get("IPHONETOOLS_PORT", "8765"))
    host   = os.environ.get("IPHONETOOLS_HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Copie iPhone v{APP_VERSION} - serveur demarre : http://localhost:{port}")
    print("Ctrl+C pour arreter.\n")
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://localhost:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServeur arrete.")


if __name__ == "__main__":
    main()
