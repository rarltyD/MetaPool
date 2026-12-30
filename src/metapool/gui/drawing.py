"""Small pictures of the interface, drawn in code: boxes with smooth corners and line icons.

Tk draws square boxes only, so buttons and fields are ttk image elements: a PNG whose middle Tk repeats. The icons are
strokes on a 20 × 20 grid. Standard library only and no icon font, so the window looks the same on Windows and on Linux.
Each picture is drawn once per process (``lru_cache``), and only where it differs: of a box its corners, of an
icon the dots around its strokes. The start of a window needs about a hundred of them.
"""

from __future__ import annotations

import base64
from functools import lru_cache
import math
import struct
import zlib


def rgb(color: str) -> tuple[int, int, int]:
    return tuple(int(color[index:index + 2], 16) for index in (1, 3, 5))


def contrast(first: str, second: str) -> float:
    """WCAG contrast of two colours; text needs 4.5 or more."""
    def light(color: str) -> float:
        parts = [value / 255 for value in rgb(color)]
        parts = [value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4 for value in parts]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]
    high, low = sorted((light(first), light(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _png(width: int, height: int, rows: list[bytes], alpha: bool) -> str:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    header = struct.pack(">IIBBBBB", width, height, 8, 6 if alpha else 2, 0, 0, 0)
    data = zlib.compress(b"".join(b"\0" + row for row in rows))
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", data)
                            + chunk(b"IEND", b"")).decode("ascii")


def _mix(first, second, share: float) -> tuple:
    share = min(1.0, max(0.0, share))
    return tuple(a + (b - a) * share for a, b in zip(first, second))


def _dot(color) -> bytes:
    return bytes(int(round(value)) for value in color)


def _to_segment(x: float, y: float, stroke: tuple) -> float:
    x1, y1, x2, y2 = stroke
    dx, dy = x2 - x1, y2 - y1
    length = dx * dx + dy * dy
    along = 0.0 if not length else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / length))
    return math.hypot(x - x1 - along * dx, y - y1 - along * dy)


def _shade(across: float, down: float, radius: float, fill, line, outside) -> tuple:
    """The colour of a box at a point so far from its left and its upper edge, near that corner."""
    dx, dy = radius - across, radius - down
    distance = math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - radius
    return fill if distance < -2 else _mix(_mix(fill, line, distance + 1.5), outside, distance + 0.5)


@lru_cache(maxsize=1024)
def box(width: int, height: int, radius: float | tuple, fill: str, line: str, outside: str, bar: str | None = None) -> str:
    """A box on the colour around it (base64 PNG). ``radius``: of all corners, or of the two at the left and the two at the
    right (a control joined to its neighbour); ``bar``: a stripe at the left edge (the chosen entry of the menu)."""
    colors = rgb(fill), rgb(line), rgb(outside)
    radii = radius if isinstance(radius, tuple) else (radius, radius)
    edge = int(max(radii)) + 2
    middle = _dot(colors[0])
    rows: list[bytes] = []
    for row in range(edge + 1):         # those of the upper corners, then the one that all between the corners are
        down = row + 0.5 if row < edge else 2.0 * edge
        sides = [[_dot(_shade(column + 0.5, down, own, *colors)) for column in range(edge)] for own in radii]
        inner = _dot(_shade(2.0 * edge, down, 0.0, *colors)) if row < edge else middle
        rows.append(b"".join(sides[0]) + inner * (width - 2 * edge) + b"".join(reversed(sides[1])))
    if bar:
        rows = [_dot(rgb(bar)) * 3 + row[9:] for row in rows]
    return _png(width, height, rows[:edge] + [rows[edge]] * (height - 2 * edge) + rows[:edge][::-1], alpha=False)


@lru_cache(maxsize=512)
def bar(before: int, room: int, height: int, length: int, color: str) -> str:
    """A bar of ``length`` in a clear picture that has ``before`` dots at its left and ``room`` for the bar (base64 PNG)."""
    row = bytes(4) * before + (_dot(rgb(color)) + b"\xff") * length + bytes(4) * (room - length)
    return _png(before + room, height, [row] * height, alpha=True)


@lru_cache(maxsize=256)
def mark(size: int, radius: float, fill: str, line: str, outside: str, strokes: tuple = (), color: str = "#000000",
         width: float = 1.0) -> str:
    """A small box with strokes inside it: a tick, a point (base64 PNG)."""
    fill_, line_, outside_, color_ = rgb(fill), rgb(line), rgb(outside), rgb(color)
    rows = []
    for row in range(size):
        data = b""
        for column in range(size):
            x, y = column + 0.5, row + 0.5
            shade = _shade(min(x, size - x), min(y, size - y), radius, fill_, line_, outside_)
            if strokes:
                shade = _mix(color_, shade, min(_to_segment(x, y, stroke) for stroke in strokes) - width + 0.5)
            data += _dot(shade)
        rows.append(data)
    return _png(size, size, rows, alpha=False)


def _arc(cx: float, cy: float, rx: float, ry: float, start: float, end: float, steps: int = 20) -> list[tuple]:
    """A piece of an ellipse as strokes; angles in degrees, clockwise from the right (y goes down)."""
    points = [(cx + rx * math.cos(math.radians(start + (end - start) * step / steps)),
               cy + ry * math.sin(math.radians(start + (end - start) * step / steps))) for step in range(steps + 1)]
    return [(*first, *second) for first, second in zip(points, points[1:])]


def _path(*points: tuple[float, float]) -> list[tuple]:
    return [(*first, *second) for first, second in zip(points, points[1:])]


ICONS: dict[str, list[tuple]] = {
    # the sections of the windows
    "new": _arc(10, 10, 7.4, 7.4, 0, 360, 28) + _path((10, 6.6), (10, 13.4)) + _path((6.6, 10), (13.4, 10)),
    "database": (_arc(10, 5, 6.4, 2.4, 0, 360, 24) + _path((3.6, 5), (3.6, 15)) + _path((16.4, 5), (16.4, 15))
                 + _arc(10, 10, 6.4, 2.4, 0, 180) + _arc(10, 15, 6.4, 2.4, 0, 180)),
    "jobs": _arc(10, 10, 7.4, 7.4, 0, 360, 28) + _path((10, 5.6), (10, 10), (13.2, 12)),
    "results": (_path((3.4, 3), (3.4, 16.6), (17, 16.6)) + _path((7.2, 13.4), (7.2, 9.6)) + _path((10.8, 13.4), (10.8, 5.6))
                + _path((14.4, 13.4), (14.4, 8))),
    # the foot of the menu
    "language": (_arc(10, 10, 7.4, 7.4, 0, 360, 28) + _arc(10, 10, 3.2, 7.4, 0, 360, 24) + _path((2.8, 10), (17.2, 10))),
    "dark": _arc(9.2, 10.8, 6.6, 6.6, 35, 280, 24) + _arc(13.4, 7.4, 6.0, 6.0, 82, 232, 18),
    "light": (_arc(10, 10, 3.4, 3.4, 0, 360, 20)
              + [(10 + 5.6 * math.cos(a), 10 + 5.6 * math.sin(a), 10 + 7.6 * math.cos(a), 10 + 7.6 * math.sin(a))
                 for a in (math.pi * step / 4 for step in range(8))]),
    "window": (_path((8.4, 4), (4, 4), (4, 16), (16, 16), (16, 11.6)) + _path((11.6, 3.6), (16.4, 3.6), (16.4, 8.4))
               + _path((9.4, 10.6), (16.2, 3.8))),
    # small marks
    "down": _path((5.5, 8), (10, 12.4), (14.5, 8)),
    "up": _path((5.5, 12.4), (10, 8), (14.5, 12.4)),
}


@lru_cache(maxsize=64)
def _coverage(name: str, size: int, width: float) -> tuple[tuple[float, ...], ...]:
    """How much of each dot the strokes of an icon cover."""
    scale, reach = size / 20, width / 2 + 0.5
    rows = [[0.0] * size for _ in range(size)]
    for stroke in ICONS[name]:
        stroke = tuple(value * scale for value in stroke)
        left, right = sorted((stroke[0], stroke[2]))
        top, bottom = sorted((stroke[1], stroke[3]))
        for row in range(max(0, int(top - reach)), min(size, int(bottom + reach) + 1)):
            for column in range(max(0, int(left - reach)), min(size, int(right + reach) + 1)):
                covered = min(1.0, reach - _to_segment(column + 0.5, row + 0.5, stroke))
                if covered > rows[row][column]:
                    rows[row][column] = covered
    return tuple(tuple(row) for row in rows)


@lru_cache(maxsize=256)
def icon(name: str, color: str, size: int = 20, width: float = 1.5) -> str:
    """A line icon on a transparent ground (base64 PNG)."""
    ink = bytes(rgb(color))
    return _png(size, size, [b"".join(ink + bytes((int(round(255 * share)),)) for share in row)
                             for row in _coverage(name, size, width)], alpha=True)
