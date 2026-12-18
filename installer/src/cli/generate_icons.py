"""Rebuild both Windows bundles: uv run python installer/src/cli/generate_icons.py"""
from io import BytesIO
from pathlib import Path

from PIL import Image
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtSvg import QSvgRenderer


ROOT = Path(__file__).resolve().parents[3]
SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def main():
    renderer = QSvgRenderer(str(ROOT / "resources" / "velide.svg"))
    if not renderer.isValid():
        raise ValueError("Cannot render the Velide icon")
    canvas = QImage(1024, 1024, QImage.Format_RGBA8888)
    canvas.fill(0)
    painter = QPainter(canvas)
    renderer.render(painter)
    painter.end()
    image = Image.frombytes(
        "RGBA", (canvas.width(), canvas.height()),
        canvas.constBits().asstring(canvas.byteCount()),
    )

    icon = BytesIO()
    image.save(icon, "ICO", sizes=[(size, size) for size in SIZES])
    # Ship every historical filename so even older shortcuts and updaters
    # referencing a specific asset pick up the same high-contrast artwork.
    for directory in (ROOT / "resources", ROOT / "installer" / "resources"):
        for name in ("velide.ico", "velide_corner.ico"):
            (directory / name).write_bytes(icon.getvalue())
        for name, size in (
            ("velide.png", 256), ("velide_white.png", 256), ("velide_36.png", 36),
        ):
            image.resize((size, size), Image.Resampling.LANCZOS).save(directory / name)


if __name__ == "__main__":
    main()
