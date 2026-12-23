"""Made-up papers: a PDF with a text layer, as a company sends it, or a photo of a page, as a phone takes it."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

FONT = Path("/System/Library/Fonts/Supplemental/Arial.ttf")


def pdf(lines: list[str]) -> bytes:
    """One A4 page. The built-in font has Latin letters only."""
    drawn = ["BT", "/F1 13 Tf", "20 TL", "60 780 Td"]
    for line in lines:
        safe = line.encode("latin-1").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        drawn += [f"({safe.decode('latin-1')}) Tj", "T*"]
    stream = "\n".join([*drawn, "ET"]).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    size = len(objects) + 1
    return out + b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        size,
        table,
        size,
        len(out),
    )


def photo(lines: list[str]) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("RGB", (1200, 1600), "#f4f1ea")
    draw = ImageDraw.Draw(page)
    for number, line in enumerate(lines):
        font = ImageFont.truetype(str(FONT), 72 if number == 0 else 52) if FONT.exists() else ImageFont.load_default(52)
        draw.text((90, 140 + number * 130), line, fill="#222222", font=font)
    out = BytesIO()
    page.save(out, "JPEG", quality=88)
    return out.getvalue()
