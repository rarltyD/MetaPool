"""MetaPool application icon: taxon rings in a round pool, drawn in code.

A Krona-like sunburst: a blue core, three groups on the inner ring and their
subgroups on the outer ring, inside a darker rim. Rendered with 4×4
supersampling into an RGBA PNG (stdlib zlib only), so Tk shows smooth edges and
the same bytes can be written to an .ico for shortcuts.
"""

from __future__ import annotations

import base64
import math
import struct
import zlib

RIM = (35, 94, 58)
CORE = (47, 122, 75)
GAP = (247, 245, 241)
# Inner ring: three groups; outer ring: two subgroups per group (light, deep).
GROUPS = [((0, 150), (63, 143, 138), [(119, 184, 177), (46, 115, 110)]),
          ((150, 255), (217, 164, 65), [(236, 200, 128), (190, 136, 40)]),
          ((255, 360), (88, 160, 108), [(150, 205, 165), (55, 120, 78)])]


def _color(x: float, y: float) -> tuple[int, int, int, int]:
    r = math.hypot(x, y)
    if r > 1.0:
        return (0, 0, 0, 0)
    if r > 0.93:
        return (*RIM, 255)
    angle = (math.degrees(math.atan2(-y, x)) + 360.0) % 360.0
    if r < 0.30:
        return (*CORE, 255)
    if r < 0.35 or 0.60 <= r < 0.65:
        return (*GAP, 255)
    for (start, end), base, subgroups in GROUPS:
        if start <= angle < end:
            # Thin white spokes between groups (and subgroups on the outer ring).
            if min(angle - start, end - angle) < 2.2:
                return (*GAP, 255)
            if r < 0.60:
                return (*base, 255)
            middle = (start + end) / 2
            if abs(angle - middle) < 1.6:
                return (*GAP, 255)
            return (*(subgroups[0] if angle < middle else subgroups[1]), 255)
    return (*GAP, 255)


def rgba(size: int, samples: int = 4, color=None) -> bytes:
    color = color or _color
    pixels = bytearray()
    radius = size / 2.0 - 0.5
    step = 1.0 / samples
    for row in range(size):
        for column in range(size):
            total = [0, 0, 0, 0]
            for sy in range(samples):
                for sx in range(samples):
                    x = (column + (sx + 0.5) * step - size / 2.0) / radius
                    y = (row + (sy + 0.5) * step - size / 2.0) / radius
                    red, green, blue, alpha = color(x, y)
                    total[0] += red * alpha
                    total[1] += green * alpha
                    total[2] += blue * alpha
                    total[3] += alpha
            alpha = total[3] / (samples * samples)
            if total[3]:
                pixels += bytes((round(total[0] / total[3]), round(total[1] / total[3]),
                                 round(total[2] / total[3]), round(alpha)))
            else:
                pixels += b"\0\0\0\0"
    return bytes(pixels)


def png(size: int, color=None) -> bytes:
    raw = rgba(size, color=color)
    rows = b"".join(b"\0" + raw[row * size * 4:(row + 1) * size * 4] for row in range(size))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def ico(sizes=(16, 24, 32, 48, 64, 128, 256), color=None) -> bytes:
    """Windows .ico with PNG-compressed images (supported since Windows Vista)."""
    images = [png(size, color) for size in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for size, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + entries + b"".join(images)


_CACHE: dict[tuple, str] = {}


def png_base64(size: int, color=None) -> str:
    """Base64 PNG for tk.PhotoImage(data=...); drawn once per size (about 0.1 s at 52 px)."""
    key = (size, color)
    if key not in _CACHE:
        _CACHE[key] = base64.b64encode(png(size, color)).decode("ascii")
    return _CACHE[key]


def apply(root, color=None) -> list:
    """Set the window/taskbar icon; returns the images so they stay referenced."""
    import tkinter as tk
    images = [tk.PhotoImage(master=root, data=png_base64(size, color)) for size in (64, 32, 16)]
    root.iconphoto(True, *images)
    return images


# MetaCleaner: MetaPool's taxon rings with a broom across them — the same family of reads, swept clean of the host. A
# white edge keeps the broom readable on the rings at 16 px.
BROOM_HANDLE = (92, 62, 38)
BROOM_BRISTLES = (226, 178, 72)
BROOM_BRISTLES_DARK = (190, 140, 45)
_BROOM_START, _BROOM_BEND = (0.62, -0.70), (-0.02, 0.10)  # handle from the top right to the binding
_BROOM_LENGTH = math.hypot(_BROOM_BEND[0] - _BROOM_START[0], _BROOM_BEND[1] - _BROOM_START[1])
_BROOM_AXIS = ((_BROOM_BEND[0] - _BROOM_START[0]) / _BROOM_LENGTH, (_BROOM_BEND[1] - _BROOM_START[1]) / _BROOM_LENGTH)


def _broom(x: float, y: float, margin: float = 0.0) -> str | None:
    """«handle», «bristles», «dark» (a bristle stripe) or None; margin widens the shape (the white edge)."""
    along = (x - _BROOM_START[0]) * _BROOM_AXIS[0] + (y - _BROOM_START[1]) * _BROOM_AXIS[1]
    across = (x - _BROOM_START[0]) * _BROOM_AXIS[1] - (y - _BROOM_START[1]) * _BROOM_AXIS[0]
    if -margin <= along <= _BROOM_LENGTH and abs(across) <= 0.065 + margin:
        return "handle"
    bristles = along - _BROOM_LENGTH
    if 0 <= bristles <= 0.62 + margin and abs(across) <= 0.13 + bristles * 0.55 + margin:
        return "dark" if int((across + 1.0) / 0.075) % 2 else "bristles"
    return None


# MetaGenus (the user's name for it): the same rings with a small tree of descent on them, one leaf of it found.
TREE, LEAF, FOUND = (74, 44, 112), (126, 84, 178), (232, 119, 46)
_BRANCHES = ((0.0, 0.78, 0.0, 0.30), (-0.52, 0.30, 0.34, 0.30), (-0.52, 0.30, -0.52, -0.48), (0.34, 0.30, 0.34, -0.06),
             (0.06, -0.06, 0.62, -0.06), (0.06, -0.06, 0.06, -0.50), (0.62, -0.06, 0.62, -0.42))
_LEAVES = ((-0.52, -0.48, LEAF), (0.06, -0.50, FOUND), (0.62, -0.42, LEAF))


def genus_color(x: float, y: float) -> tuple[int, int, int, int]:
    base = _color(x, y)
    if base[3] == 0:
        return base
    leaf = min((math.hypot(x - at, y - up), color) for at, up, color in _LEAVES)
    branch = min(math.hypot(x - min(max(x, min(a, c)), max(a, c)), y - min(max(y, min(b, d)), max(b, d))) for a, b, c, d in _BRANCHES)
    if leaf[0] <= 0.17:
        return (*leaf[1], 255)
    if branch <= 0.075:
        return (*TREE, 255)
    return (*GAP, 255) if leaf[0] <= 0.24 or branch <= 0.15 else base


def cleaner_color(x: float, y: float) -> tuple[int, int, int, int]:
    base = _color(x, y)
    if base[3] == 0:
        return base
    part = _broom(x, y)
    if part == "handle":
        return (*BROOM_HANDLE, 255)
    if part in ("bristles", "dark"):
        return (*(BROOM_BRISTLES if part == "bristles" else BROOM_BRISTLES_DARK), 255)
    if _broom(x, y, margin=0.06):
        return (*GAP, 255)
    return base
