"""Image handling: normalisation, gallery contact sheets, change detection."""

from __future__ import annotations

import base64
import io
import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


def load_image(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    return img.convert("RGB")


def fit(img: Image.Image, max_px: int) -> Image.Image:
    """Downscale so the long side is at most ``max_px`` (never upscales)."""
    if max(img.size) <= max_px:
        return img
    out = img.copy()
    out.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
    return out


def to_jpeg(img: Image.Image, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


def _font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def contact_sheet(
    entries: list[tuple[str, list[Path]]], tile_px: int = 320, max_refs: int = 2
) -> bytes | None:
    """Tile reference photos into one labeled JPEG.

    ``entries`` is ``[(label, [paths...]), ...]``; each tile is captioned with
    its label so the model can answer with the gallery id it sees.
    Returns ``None`` when there are no reference images.
    """
    tiles: list[tuple[str, Image.Image]] = []
    for label, paths in entries:
        for path in paths[:max_refs]:
            img = Image.open(path)
            img = ImageOps.exif_transpose(img).convert("RGB")
            tiles.append((label, ImageOps.pad(img, (tile_px, tile_px * 3 // 4))))
    if not tiles:
        return None
    caption_h = max(20, tile_px // 10)
    cols = min(4, len(tiles))
    rows = math.ceil(len(tiles) / cols)
    th = tile_px * 3 // 4
    sheet = Image.new("RGB", (cols * tile_px, rows * (th + caption_h)), "white")
    draw = ImageDraw.Draw(sheet)
    font = _font(caption_h - 6)
    for i, (label, img) in enumerate(tiles):
        x = (i % cols) * tile_px
        y = (i // cols) * (th + caption_h)
        draw.rectangle([x, y, x + tile_px - 1, y + caption_h - 1], fill="black")
        draw.text((x + 6, y + 2), label, fill="white", font=font)
        sheet.paste(img, (x, y + caption_h))
    return to_jpeg(sheet, 85)


@dataclass
class ChangeDetector:
    """Cheap scene-change score: mean abs difference of tiny grayscale frames."""

    size: tuple[int, int] = (64, 36)
    _last: bytes | None = None

    def score(self, img: Image.Image) -> float:
        """Return change in [0, 1] versus the previous frame (1.0 on first call)."""
        small = img.convert("L").resize(self.size, Image.Resampling.BILINEAR).tobytes()
        prev, self._last = self._last, small
        if prev is None or len(prev) != len(small):
            return 1.0
        return sum(abs(a - b) for a, b in zip(prev, small, strict=True)) / (255 * len(small))
