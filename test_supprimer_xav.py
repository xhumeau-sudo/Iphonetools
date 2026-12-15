"""
Test suppression album "Xav" sur iPhone.
Lance en mode DRY_RUN=True pour voir les fichiers sans rien supprimer.
Passe DRY_RUN=False pour supprimer réellement.
"""
import asyncio
import re
import sqlite3
import tempfile
from pathlib import Path

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

KEYWORD  = "Maison"   # correspondance exacte
DRY_RUN  = False


async def main():
    print(f"Mode : {'PRÉVISUALISATION (rien ne sera supprimé)' if DRY_RUN else '*** SUPPRESSION RÉELLE ***'}")
    print("Connexion iPhone...")

    lockdown = await create_using_usbmux()
    print(f"Connecté : {lockdown.display_name}  iOS {lockdown.product_version}\n")

    afc = AfcService(lockdown)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)

        # Télécharge Photos.sqlite
        print("Lecture Photos.sqlite...")
        db_path = tmp / "Photos.sqlite"
        db_path.write_bytes(await afc.get_file_contents("/PhotoData/Photos.sqlite"))
        for ext in ("-wal", "-shm"):
            try:
                (tmp / f"Photos.sqlite{ext}").write_bytes(
                    await afc.get_file_contents(f"/PhotoData/Photos.sqlite{ext}")
                )
            except Exception:
                pass

        conn = sqlite3.connect(str(db_path))

        # Trouve la table de jointure
        jt = ac = asc = None
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ):
            if not (name.startswith("Z_") and name.endswith("ASSETS")):
                continue
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
            albums_col = next((c for c in cols if re.fullmatch(r"Z_\d+ALBUMS", c)), None)
            assets_col = next((c for c in cols if re.fullmatch(r"Z_\d+ASSETS", c)), None)
            if albums_col and assets_col:
                jt, ac, asc = name, albums_col, assets_col
                break

        if not jt:
            print("ERREUR : table de jointure introuvable.")
            return

        # Cherche les albums correspondant au mot-clé
        albums = conn.execute("""
            SELECT Z_PK, ZTITLE FROM ZGENERICALBUM
            WHERE ZTITLE IS NOT NULL
              AND ZTRASHEDSTATE = 0
              AND LOWER(ZTITLE) = ?
        """, (KEYWORD.lower(),)).fetchall()

        if not albums:
            print(f"Aucun album trouvé contenant '{KEYWORD}'.")
            conn.close()
            return

        total_deleted = 0
        total_errors  = 0

        for album_pk, album_title in albums:
            files = conn.execute(f"""
                SELECT DISTINCT '/' || a.ZDIRECTORY || '/' || a.ZFILENAME, a.ZFILENAME,
                       a.Z_PK
                FROM  {jt}   j
                JOIN  ZASSET a ON a.Z_PK = j.{asc}
                WHERE j.{ac} = ?
                  AND a.ZDIRECTORY LIKE 'DCIM/%'
                ORDER BY a.ZDATECREATED
            """, (album_pk,)).fetchall()

            print(f"Album : {album_title}  ({len(files)} fichiers)")

            asset_pks = []
            for afc_path, filename, asset_pk in files:
                if DRY_RUN:
                    print(f"  [DRY] {afc_path}")
                    total_deleted += 1
                else:
                    asset_pks.append(asset_pk)
                    print(f"  [DB] {filename}")
                    total_deleted += 1

            if not DRY_RUN and asset_pks:
                # Désactive les triggers CoreData iOS avant les modifications
                triggers = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
                for (tname,) in triggers:
                    conn.execute(f"DROP TRIGGER IF EXISTS [{tname}]")

                # Marque les photos comme supprimées
                conn.execute(
                    f"UPDATE ZASSET SET ZTRASHEDSTATE = 1 WHERE Z_PK IN ({','.join(['?']*len(asset_pks))})",
                    asset_pks,
                )
                # Supprime l'album
                conn.execute(f"DELETE FROM {jt} WHERE {ac} = ?", (album_pk,))
                conn.execute("UPDATE ZGENERICALBUM SET ZTRASHEDSTATE = 1 WHERE Z_PK = ?", (album_pk,))
                conn.commit()
                print(f"  [OK] '{album_title}' marqué supprimé dans Photos.sqlite")

        if not DRY_RUN:
            conn.close()
            # Réécrit Photos.sqlite modifié sur l'iPhone
            print("\nRéécriture de Photos.sqlite sur l'iPhone...")
            db_data = db_path.read_bytes()
            await afc.set_file_contents("/PhotoData/Photos.sqlite", db_data)
            # Supprime WAL/SHM pour forcer un checkpoint propre
            for ext in ("-wal", "-shm"):
                try:
                    await afc.rm(f"/PhotoData/Photos.sqlite{ext}")
                except Exception:
                    pass
            print("[OK] Base de données mise à jour.")
        else:
            conn.close()

    print(f"\n{'Fichiers à supprimer' if DRY_RUN else 'Fichiers supprimés'} : {total_deleted}")
    if total_errors:
        print(f"Erreurs : {total_errors}")


asyncio.run(main())
