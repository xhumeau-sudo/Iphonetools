"""Test : est-ce qu'AFC autorise l'écriture dans DCIM ?"""
import asyncio
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService

# Fichier de test connu (toujours présent sur l'iPhone)
TEST_PATH = "/DCIM/108APPLE/IMG_8129.HEIC"

async def main():
    lockdown = await create_using_usbmux()
    print(f"Connecté : {lockdown.display_name}")
    afc = AfcService(lockdown)

    # Teste lecture
    try:
        data = await afc.get_file_contents(TEST_PATH)
        print(f"Lecture OK ({len(data):,} octets)")
    except Exception as e:
        print(f"Lecture échouée : {e}")
        return

    # Teste écriture (remplacement par fichier vide)
    try:
        await afc.set_file_contents(TEST_PATH, b"")
        print("Ecriture OK — AFC autorise l'écriture dans DCIM")
    except Exception as e:
        print(f"Ecriture refusée : {e}")

asyncio.run(main())
