"""Shared figure helpers for the parsers: decode and re-encode images as PNG, collect candidates
and apply the per-document limits (CLAUDE.md section 7.1).

Security: the original image bytes are never stored or served. Every image is decoded by pymupdf and
written again as PNG (alpha stripped, longest side at most ``MAX_SIDE_PX``); formats pymupdf cannot
decode (EMF, WMF, SVG...) are skipped. The pixel size is read from the header BEFORE decoding, so a
decompression bomb is refused without allocating its pixels. Figure problems never fail a
document: callers treat every error here as "no figure".
"""

import hashlib
import re
import struct
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.ingestion.parsers.base import (
    Deadline,
    ParsedFigure,
    ParseLimitError,
    ParseLimits,
    clean_text,
)

MAX_SIDE_PX = 1600
MAX_SOURCE_PIXELS = 16_000_000  # refuse to decode anything larger (a "bomb" or a huge scan)
MAX_PAGES_PER_HASH = 3  # an image that repeats on more pages is a logo or a background
MAX_CAPTION_CHARS = 200
FIGURE_TIME_SHARE = 0.5  # figures get at most this share of PARSE_TIMEOUT_S, then only text is kept
CAPTION_START = re.compile(r"^\s*(?:fig(?:ure)?\.?\s*\d+|abb(?:ildung)?\.?\s*\d+)", re.IGNORECASE)


def _png_size(data: bytes) -> tuple[int, int] | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return width, height
    return None


def _gif_size(data: bytes) -> tuple[int, int] | None:
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return width, height
    return None


def _bmp_size(data: bytes) -> tuple[int, int] | None:
    if data[:2] == b"BM" and len(data) >= 26:
        width, height = struct.unpack("<ii", data[18:26])
        return abs(width), abs(height)
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"\xff\xd8":
        return None
    position = 2
    limit = min(len(data), 1_000_000)
    while position + 9 < limit:
        if data[position] != 0xFF:
            position += 1
            continue
        marker = data[position + 1]
        if marker == 0xFF:
            position += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # markers without a length
            position += 2
            continue
        length = struct.unpack(">H", data[position + 2 : position + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[position + 5 : position + 9])
            return width, height
        position += 2 + max(length, 2)
    return None


def image_size(data: bytes) -> tuple[int, int] | None:
    """Pixel size from the header of a PNG, JPEG, GIF or BMP; ``None`` for anything else."""
    for reader in (_png_size, _jpeg_size, _gif_size, _bmp_size):
        size = reader(data)
        if size is not None:
            return size
    return None


def _flatten(pix: Any) -> Any:
    """Draw a pixmap with transparency onto white (transparent areas must not turn black)."""
    import pymupdf

    doc = pymupdf.open()
    try:
        page = doc.new_page(width=pix.width, height=pix.height)
        page.insert_image(page.rect, pixmap=pix)
        return page.get_pixmap(alpha=False)
    finally:
        doc.close()


def encode_pixmap(pix: Any, min_px: int) -> tuple[bytes, int, int] | None:
    """A pymupdf ``Pixmap`` as PNG: no alpha, RGB or grey, longest side at most ``MAX_SIDE_PX``.
    ``None`` when it is smaller than ``min_px`` on either side or unusable."""
    import pymupdf

    if pix.width < min_px or pix.height < min_px or pix.width * pix.height > MAX_SOURCE_PIXELS:
        return None
    if pix.colorspace is None:  # an image mask, not a picture
        return None
    if pix.colorspace is not None and pix.colorspace.n not in (1, 3):  # CMYK and friends
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if pix.alpha:
        pix = _flatten(pix)
    longest = max(pix.width, pix.height)
    if longest > MAX_SIDE_PX:
        ratio = MAX_SIDE_PX / longest
        pix = pymupdf.Pixmap(
            pix, max(1, round(pix.width * ratio)), max(1, round(pix.height * ratio))
        )
    return bytes(pix.tobytes("png")), int(pix.width), int(pix.height)


def encode_image_bytes(data: bytes, min_px: int) -> tuple[bytes, int, int] | None:
    """Decode an embedded image (PNG, JPEG, GIF, BMP) and return it re-encoded, or ``None`` when
    it is too small, too large, or in a format that cannot be decoded."""
    import pymupdf

    size = image_size(data)
    if size is None:
        return None
    width, height = size
    if width < min_px or height < min_px or width * height > MAX_SOURCE_PIXELS:
        return None
    try:
        return encode_pixmap(pymupdf.Pixmap(data), min_px)
    except Exception:
        return None


def make_caption(text: str | None) -> str | None:
    if not text:
        return None
    flat = " ".join(clean_text(text).split())
    return flat[:MAX_CAPTION_CHARS].rstrip() or None


def is_caption(text: str) -> bool:
    return CAPTION_START.match(text) is not None


def normalise_anchor(text: str, length: int = 60) -> str | None:
    """The last ``length`` characters of a paragraph, whitespace collapsed (to find it later)."""
    flat = " ".join(text.split())
    return flat[-length:] if flat else None


@dataclass
class _Candidate:
    png: bytes
    width: int
    height: int
    sha256: str
    page: int | None
    slide_number: int | None
    heading_path: tuple[str, ...]
    caption: str | None
    anchor: str | None


class FigureCollector:
    """Collects figure candidates in reading order, then ``finalize`` applies the document limits:
    a picture seen in more than ``MAX_PAGES_PER_HASH`` places is dropped (logo, background), an
    identical picture twice at the same place is kept once, and the count and total bytes are
    capped (the rest is skipped)."""

    def __init__(self, limits: ParseLimits) -> None:
        self._limits = limits
        self._candidates: list[_Candidate] = []
        self._bytes = 0
        self._deadline = Deadline(limits.timeout_s * FIGURE_TIME_SHARE)
        self._out_of_time = False
        self._encoded: dict[str, tuple[bytes, int, int] | None] = {}

    @property
    def enabled(self) -> bool:
        return self._limits.figures_enabled

    @property
    def min_px(self) -> int:
        return self._limits.figure_min_px

    @property
    def full(self) -> bool:
        """Enough candidates gathered; parsers stop looking (keeps memory bounded)."""
        return (
            len(self._candidates) >= self._limits.figure_max_per_document * 2
            or self._bytes >= self._limits.figure_max_bytes * 2
        )

    @property
    def out_of_time(self) -> bool:
        """The figure time budget is spent; figure work stops, the document text is kept."""
        if not self._out_of_time:
            try:
                self._deadline.check()
            except ParseLimitError:
                self._out_of_time = True
        return self._out_of_time

    @property
    def active(self) -> bool:
        """Figures are on, there is room for more and the time budget is not spent."""
        return self.enabled and not self.full and not self.out_of_time

    def encode_blob(self, blob: bytes) -> tuple[str, tuple[bytes, int, int] | None]:
        """Decode an embedded image once per unique content (``sha256`` of the source bytes):
        a picture repeated on many slides or pages costs one decode. Returns the content key and
        the PNG (``None`` = unusable)."""
        key = hashlib.sha256(blob).hexdigest()
        if key not in self._encoded:
            self._encoded[key] = encode_image_bytes(blob, self.min_px)
        return key, self._encoded[key]

    def add(
        self,
        encoded: tuple[bytes, int, int],
        *,
        page: int | None = None,
        slide_number: int | None = None,
        heading_path: tuple[str, ...] = (),
        caption: str | None = None,
        anchor: str | None = None,
    ) -> None:
        if self.full:
            return
        png, width, height = encoded
        self._bytes += len(png)
        self._candidates.append(
            _Candidate(
                png,
                width,
                height,
                hashlib.sha256(png).hexdigest(),
                page,
                slide_number,
                heading_path,
                make_caption(caption),
                anchor,
            )
        )

    def finalize(self) -> list[ParsedFigure]:
        places: dict[str, set[object]] = defaultdict(set)
        for c in self._candidates:
            places[c.sha256].add((c.page, c.slide_number, c.anchor if c.page is None else None))
        repeated = {sha for sha, found in places.items() if len(found) > MAX_PAGES_PER_HASH}
        seen: set[tuple[str, int | None, int | None, str | None]] = set()
        figures: list[ParsedFigure] = []
        total = 0
        for c in self._candidates:
            key = (c.sha256, c.page, c.slide_number, c.anchor)
            if c.sha256 in repeated or key in seen:
                continue
            if len(figures) >= self._limits.figure_max_per_document:
                break
            if total + len(c.png) > self._limits.figure_max_bytes:
                continue
            seen.add(key)
            total += len(c.png)
            figures.append(
                ParsedFigure(
                    png=c.png,
                    width=c.width,
                    height=c.height,
                    sha256=c.sha256,
                    page=c.page,
                    slide_number=c.slide_number,
                    heading_path=c.heading_path,
                    caption=c.caption,
                    anchor=c.anchor,
                )
            )
        return figures


def link_to_chunk(figure: ParsedFigure, chunks: Sequence[Any]) -> int | None:
    """The chunk ordinal a figure without a page or slide (DOCX) belongs to: the last chunk that
    contains the tail of the paragraph before it, else the first chunk of its section. PDF and PPTX
    figures are found by page or slide at read time, so they return ``None`` here."""
    if figure.page is not None or figure.slide_number is not None:
        return None
    if figure.anchor:
        for chunk in reversed(chunks):
            if figure.anchor in " ".join(str(chunk.text).split()):
                return int(chunk.ordinal)
    wanted = " > ".join(figure.heading_path)
    if wanted:
        for chunk in chunks:
            if chunk.section_path == wanted:
                return int(chunk.ordinal)
    return int(chunks[0].ordinal) if chunks and not wanted else None
