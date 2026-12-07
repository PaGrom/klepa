"""Two photos of one picture (the owner, 2026-12-07). Telegram compresses a photo anew at each sending, so one
picture sent twice as a photo arrives with other bytes, and the sha256 check of #62 cannot see it. Here the pictures
themselves are compared: the same size, and at SIDE pixels wide no point of any colour apart by more than MOST nor all
of them by more than MEAN on average. A recompression moves points by a few levels; one digit changed on the same bill
moves some by tens. When unsure the answer is "another picture": a second record costs less than a lost one. Pillow
comes with the processing extra: without it no two photos are the same."""

from __future__ import annotations

import io
from pathlib import Path

SIDE = 256
MOST = 28  # of 255: a recompression measured up to 19, one pale digit changed 39 (the owner's bill, 2026-12-07)
MEAN = 2.0


def _colours(picture: bytes | Path):  # type: ignore[no-untyped-def]
    from PIL import Image, ImageOps

    source = io.BytesIO(picture) if isinstance(picture, bytes) else picture
    with Image.open(source) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


def same_picture(first: bytes | Path, second: bytes | Path) -> bool:
    """Whether two photos show one picture; never true for what is not a picture or without Pillow."""
    try:
        from PIL import ImageChops

        a, b = _colours(first), _colours(second)
    except Exception:  # no Pillow, a file gone, or no picture: not the same
        return False
    if a.size != b.size:
        return False
    height = max(1, round(a.height * SIDE / a.width))
    difference = ImageChops.difference(a.resize((SIDE, height)), b.resize((SIDE, height)))
    histogram = difference.histogram()  # 256 levels for each of red, green and blue
    bands = [histogram[start : start + 256] for start in (0, 256, 512)]
    if any(any(band[MOST + 1 :]) for band in bands):
        return False
    mean = sum(level * count for band in bands for level, count in enumerate(band)) / (3 * SIDE * height)
    return bool(mean <= MEAN)
