"""Draw the Videx icon and write it where the collector and the server load it from.

    uv run python scripts/make_icon.py

The icon is a white V with a play triangle in its notch, on a tile in the catalog's accent
color. Change the drawing below, run this, and commit the .ico files it writes: neither app
draws the icon itself. Each size is drawn on its own rather than scaled down from the largest,
and the smallest ones leave out the triangle, which would only blur there.
"""

import struct
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPolygonF

PACKAGES = Path(__file__).resolve().parent.parent / "packages"
# One copy per app, because the server and the collector never use each other's files.
OUTPUTS = (
    PACKAGES / "collector/src/videx_collector/ui/videx.ico",
    PACKAGES / "server/src/videx_server/web/static/favicon.ico",
)

# The sizes Windows and browsers ask for at the usual display scalings.
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
TRIANGLE_FROM = 32  # The smallest size the play triangle is drawn at.

TILE = QColor("#2b59c3")  # --accent in the catalog's style.css
LETTER = QColor("#ffffff")
TRIANGLE = QColor("#ffc94d")

# Coordinates on a 32 x 32 grid.
GRID = 32
CORNER = 7.0
V = ((3.5, 8), (8.7, 8), (16, 21.6), (23.3, 8), (28.5, 8), (18.4, 26.5), (13.6, 26.5))
PLAY = ((13, 5), (20.6, 9.4), (13, 13.8))


def polygon(points: tuple[tuple[float, float], ...]) -> QPolygonF:
    return QPolygonF([QPointF(x, y) for x, y in points])


def draw(size: int) -> QImage:
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.scale(size / GRID, size / GRID)
    painter.setBrush(TILE)
    painter.drawRoundedRect(QRectF(0, 0, GRID, GRID), CORNER, CORNER)
    painter.setBrush(LETTER)
    painter.drawPolygon(polygon(V))
    if size >= TRIANGLE_FROM:
        painter.setBrush(TRIANGLE)
        painter.drawPolygon(polygon(PLAY))
    painter.end()
    return image


def png(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise RuntimeError("Qt could not write a PNG image")
    return bytes(buffer.data().data())


def ico(images: list[QImage]) -> bytes:
    """An .ico file holding each image as a PNG (Qt itself writes only one image per file)."""
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = len(header) + 16 * len(images)
    entries, data = b"", b""
    for image in images:
        content = png(image)
        side = image.width() % 256  # The format writes 256 as 0.
        entries += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(content), offset)
        offset += len(content)
        data += content
    return header + entries + data


def main() -> None:
    icon = ico([draw(size) for size in SIZES])
    for path in OUTPUTS:
        path.write_bytes(icon)
        print(f"Wrote {path} ({len(icon)} bytes)")  # noqa: T201 — a command-line script


if __name__ == "__main__":
    main()
