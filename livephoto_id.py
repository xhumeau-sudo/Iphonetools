"""
Identifiant Live Photo (« content identifier ») : le même UUID est écrit dans la
photo (MakerNote Apple, tag 0x0011) et dans sa vidéo .MOV (clé QuickTime
com.apple.quicktime.content.identifier). Il permet d'associer une vidéo à sa
photo quel que soit le nom des fichiers.
"""
import struct
from pathlib import Path

from PIL import Image
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

PHOTO_EXTS = {".heic", ".jpg", ".jpeg"}


def photo_content_id(path: Path) -> str | None:
    """UUID Live Photo lu dans le MakerNote Apple d'une photo, ou None."""
    try:
        with Image.open(path) as im:
            mn = im.getexif().get_ifd(0x8769).get(0x927C)
    except Exception:
        return None
    if not mn or not mn.startswith(b"Apple iOS\0"):
        return None
    endian = ">" if mn[12:14] == b"MM" else "<"
    try:
        (n,) = struct.unpack_from(endian + "H", mn, 14)
        for i in range(n):
            tag, typ, cnt, val = struct.unpack_from(endian + "HHI4s", mn, 16 + 12 * i)
            if tag == 0x0011 and typ == 2:  # ContentIdentifier, ASCII
                raw = val[:cnt] if cnt <= 4 else mn[struct.unpack(endian + "I", val)[0]:][:cnt]
                return raw.rstrip(b"\0").decode("ascii").upper() or None
    except Exception:
        return None
    return None


def _atoms(buf: bytes, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size, typ = struct.unpack_from(">I4s", buf, pos)
        hdr = 8
        if size == 1:
            (size,) = struct.unpack_from(">Q", buf, pos + 8)
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            return
        yield typ, pos + hdr, min(pos + size, end)
        pos += size


def mov_content_id(data: bytes) -> str | None:
    """UUID Live Photo lu dans moov/meta (keys + ilst) d'une vidéo .MOV, ou None."""
    try:
        moov = next(((s, e) for t, s, e in _atoms(data, 0, len(data)) if t == b"moov"), None)
        if not moov:
            return None
        meta = next(((s, e) for t, s, e in _atoms(data, *moov) if t == b"meta"), None)
        if not meta:
            return None
        keys, ilst = {}, None
        for t, s, e in _atoms(data, *meta):
            if t == b"keys":
                (cnt,) = struct.unpack_from(">I", data, s + 4)
                p = s + 8
                for idx in range(1, cnt + 1):
                    (ks,) = struct.unpack_from(">I", data, p)
                    keys[idx] = data[p + 8:p + ks].decode("utf-8", "replace")
                    p += ks
            elif t == b"ilst":
                ilst = (s, e)
        if not ilst:
            return None
        for t, s, e in _atoms(data, *ilst):
            idx = struct.unpack(">I", t)[0]
            if keys.get(idx) != "com.apple.quicktime.content.identifier":
                continue
            for t2, s2, e2 in _atoms(data, s, e):
                if t2 == b"data":
                    return data[s2 + 8:e2].decode("utf-8", "replace").strip("\0").upper() or None
    except Exception:
        return None
    return None
