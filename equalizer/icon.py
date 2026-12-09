"""App icon loaded from bundled files, not the system icon theme.

Relying on QIcon.fromTheme() meant the icon only rendered correctly if the
desktop's *active* icon theme happened to carry an "audio-equalizer" icon.
On this machine the active theme (Mint-Y-Sand) doesn't, so the window and
especially the system tray icon rendered as an unrecognizable blank/generic
glyph -- which is why the tray icon couldn't be found to quit from. Bundling
the PNGs sidesteps icon-theme resolution entirely.
"""
from pathlib import Path

from PyQt6.QtGui import QIcon

ICONS_DIR = Path(__file__).parent / "icons"
SIZES = (16, 24, 32, 48, 64, 96, 256)


def load_app_icon():
    icon = QIcon()
    for size in SIZES:
        path = ICONS_DIR / f"audio-equalizer-{size}.png"
        if path.exists():
            icon.addFile(str(path))
    return icon


# Button icons, drawn in code (same reason as above: no dependence on the
# icon theme). Drawn on a 64x64 canvas; Qt scales them down smoothly.
def _draw_icon(color, draw):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor, QPainter, QPen, QPixmap

    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 7)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    draw(painter)
    painter.end()
    return QIcon(pixmap)


def power_icon(color):
    """The standard power symbol: a broken circle with a bar through the gap."""
    def draw(painter):
        # Qt angles are in 1/16 degree, counter-clockwise from 3 o'clock;
        # leave a 70-degree gap centred on 12 o'clock.
        painter.drawArc(10, 12, 44, 44, (90 + 35) * 16, (360 - 70) * 16)
        painter.drawLine(32, 6, 32, 32)
    return _draw_icon(color, draw)


def refresh_icon(color):
    """A circular arrow."""
    def draw(painter):
        from PyQt6.QtCore import QPointF
        from PyQt6.QtGui import QBrush, QPolygonF

        painter.drawArc(12, 12, 40, 40, 60 * 16, 290 * 16)
        # Arrowhead at the arc's open end (60 degrees, upper right).
        painter.setBrush(QBrush(painter.pen().color()))
        painter.drawPolygon(QPolygonF([
            QPointF(52, 4), QPointF(54, 26), QPointF(34, 18),
        ]))
    return _draw_icon(color, draw)
