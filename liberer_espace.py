"""Remplace les fichiers des albums supprimés par des fichiers vides pour libérer l'espace."""
import asyncio
import re
import sqlite3
import tempfile
from pathlib import Path

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService


async def main():
    print("Connexion iPhone...")
    lockdown = await create_using_usbmux()
    print(f"Connecté : {lockdown.display_name}  iOS {lockdown.product_version}\n")

    afc = AfcService(lockdown)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)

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

        # Récupère tous les fichiers marqués comme supprimés (ZTRASHEDSTATE=1)
        files = conn.execute("""
            SELECT '/' || ZDIRECTORY || '/' || ZFILENAME, ZFILENAME
            FROM ZASSET
            WHERE ZTRASHEDSTATE = 1
              AND ZDIRECTORY LIKE 'DCIM/%'
        """).fetchall()

        conn.close()

    print(f"{len(files)} fichiers à vider\n")

    freed    = 0
    errors   = 0
    total_bytes = 0

    for afc_path, filename in files:
        try:
            # Mesure la taille avant
            data = await afc.get_file_contents(afc_path)
            size = len(data)
            # Remplace par fichier vide
            await afc.set_file_contents(afc_path, b"")
            total_bytes += size
            freed += 1
            print(f"  [OK] {filename}  ({size//1024} Ko libérés)")
        except Exception as e:
            errors += 1
            print(f"  [ERR] {filename} — {e}")

    print(f"\nTerminé !")
    print(f"  Fichiers vidés : {freed}")
    print(f"  Erreurs        : {errors}")
    print(f"  Espace libéré  : {total_bytes // (1024*1024)} Mo")


asyncio.run(main())
