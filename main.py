#!/usr/bin/env python3
import os
import sys
from pathlib import Path

from PyQt6.QtGui import QFontDatabase
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import QApplication

from equalizer.gui import MainWindow
from equalizer.icon import load_app_icon
from equalizer.theme import apply_dark_theme

FONTS_DIR = Path(__file__).parent / "equalizer" / "fonts"

# One MetalEQ per user: a second launch asks the running one to show its
# window and exits. (Two copies would fight over the same virtual sink.)
# Per user (os.getuid doesn't exist on Windows).
INSTANCE_SERVER = f"metal-eq-{os.getuid() if hasattr(os, 'getuid') else os.environ.get('USERNAME', 'user')}"


def _show_running_instance():
    """True if another MetalEQ answered (and was asked to show itself)."""
    socket = QLocalSocket()
    socket.connectToServer(INSTANCE_SERVER)
    if not socket.waitForConnected(500):
        return False
    socket.write(b"show")
    socket.waitForBytesWritten(500)
    socket.disconnectFromServer()
    return True


def _listen_for_new_launches(window):
    # Nobody answered, so any socket file left is from a crashed run.
    QLocalServer.removeServer(INSTANCE_SERVER)
    server = QLocalServer(window)
    server.newConnection.connect(
        lambda: (server.nextPendingConnection().deleteLater(), window._show_window())
    )
    server.listen(INSTANCE_SERVER)
    return server


def main():
    app = QApplication(sys.argv)
    if _show_running_instance():
        return 0
    for font_file in ("Cinzel.ttf", "SpaceGrotesk.ttf"):
        font_path = FONTS_DIR / font_file
        if font_path.exists():
            QFontDatabase.addApplicationFont(str(font_path))
    apply_dark_theme(app)
    app.setQuitOnLastWindowClosed(False)
    icon = load_app_icon()
    app.setWindowIcon(icon)
    window = MainWindow()
    window.setWindowIcon(icon)
    _listen_for_new_launches(window)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
