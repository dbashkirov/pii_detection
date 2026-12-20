"""Rebuild static PDF pages from reviewed text and explicitly allowed pixels.

Never import pages, resources, fonts, links or objects into the output PDF.
"""
import math
import os
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from .contracts import Document, Policy, Reject


_FONT = "DocumentSans"
_DRAWING = {b"S", b"s", b"F", b"f", b"f*", b"B", b"B*", b"b", b"b*", b"sh"}
_STATIC = frozenset(
    b"q Q cm w J j M d ri i gs m l c v y h re n W W* BT ET Tc Tw Tz TL Tf Tr Ts Td TD "
    b"Tm T* Tj TJ ' \" d0 d1 CS cs SC SCN sc scn G g RG rg K k MP DP BMC BDC EMC BX EX".split()
)


def _point(matrix, x, y):
    a, b, c, d, e, f = matrix
    return a * x + c * y + e, b * x + d * y + f


def _corners(x, y, w, h):
    return ((x, y), (x + w, y), (x, y + h), (x + w, y + h))


class _Visibility:
    """Conservative overlap guard, not a PDF renderer.

    Record earlier text in a bounded bitmap. Reject artwork that could hide
    it before dropping paths or moving images behind the text. Cost per
    operation stays bounded even on pages with thousands of drawing paths.
    """
    def __init__(self, width, height):
        self.scale = 1023 / max(width, height)
        self.rows = [0] * 1024
        self.bounds = None
        self.width = 1
        self.stack = []

    def _mark_or_check(self, points, *, mark=False, pad=0):
        xs, ys = zip(*points)

        def cell(v):
            return max(0, min(1023, int(v * self.scale)))

        left, right = cell(min(xs) - pad), cell(max(xs) + pad)
        mask = ((1 << (right - left + 1)) - 1) << left
        for i in range(cell(min(ys) - pad), cell(max(ys) + pad) + 1):
            if mark:
                self.rows[i] |= mask
            elif self.rows[i] & mask:
                raise Reject("hidden_pdf_text")

    def text(self, text, cm, tm, size):
        # Approximate each glyph by one em, including space for descenders.
        box = _corners(0, -0.25 * size, len(text.rstrip("\r\n")) * size, 1.25 * size)
        self._mark_or_check((_point(cm, *_point(tm, *p)) for p in box), mark=True)

    def command(self, op, args, cm):
        if op == b"q":
            self.stack.append(self.width)
        elif op == b"Q" and self.stack:
            self.width = self.stack.pop()
        elif op == b"w":
            self.width = float(args[0])
        elif op == b"Tr" and args[0] in (3, 7):
            raise Reject("hidden_pdf_text")
        elif op in (b"Do", b"INLINE IMAGE"):
            self._mark_or_check(_point(cm, *p) for p in _corners(0, 0, 1, 1))
        elif op in (b"re", b"m", b"l", b"c", b"v", b"y"):
            points = _corners(*args) if op == b"re" else zip(args[::2], args[1::2])
            corners = [_point(cm, *p) for p in points]
            xs, ys = zip(*corners, *(self.bounds or ()))
            self.bounds = ((min(xs), min(ys)), (max(xs), max(ys)))
        elif op == b"n":
            self.bounds = None
        elif op in _DRAWING:
            if op == b"sh" and any(self.rows):
                raise Reject("hidden_pdf_text")
            stroke = self.width * max(math.hypot(*cm[:2]), math.hypot(*cm[2:4]))
            # Thin table rules and borders do not conceal a normal text line.
            if self.bounds and (op not in (b"s", b"S") or stroke >= 3):
                self._mark_or_check(self.bounds, pad=stroke / 2 if op in (b"s", b"S") else 0)
            self.bounds = None


@dataclass
class _Page:
    width: float
    height: float
    positions: list = field(default_factory=list)
    images: list = field(default_factory=list)

    def render(self, canvas, text):
        canvas.setPageSize((self.width, self.height))
        for matrix, png in self.images:
            canvas.saveState()
            canvas.transform(*matrix)
            canvas.drawImage(ImageReader(BytesIO(png)), 0, 0, 1, 1, mask="auto")
            canvas.restoreState()

        # A replacement may change line boundaries. Reflow when coordinates no
        # longer correspond to complete lines (e.g. multiple text runs per line).
        lines = [s for s in text.splitlines() if s.strip()]
        use_positions = len(self.positions) == len(lines)
        step = min(15, self.height / (len(lines) + 1))
        for i, line in enumerate(lines):
            x, y, size = 0.04 * self.width, self.height - step * (i + 1), step * 0.8
            if use_positions:
                x, y, size = self.positions[i]
            canvas.setFont(_FONT, size)
            width = pdfmetrics.stringWidth(line, _FONT, size)
            scale = min(1.0, (self.width - x) / max(1, width))
            canvas.saveState()
            canvas.translate(x, y)
            canvas.scale(scale, 1)
            canvas.drawString(0, 0, line)
            canvas.restoreState()
        canvas.showPage()


def _write(pages, texts, output):
    if _FONT not in pdfmetrics.getRegisteredFontNames():
        font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        if os.name == "nt":
            font = Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf"
        if not font.is_file():
            raise Reject("missing_pdf_font", 503)
        pdfmetrics.registerFont(TTFont(_FONT, str(font)))
    canvas = Canvas(str(output), invariant=True)
    for page, text in zip(pages, texts, strict=True):
        page.render(canvas, text)
    canvas.save()


def _check_features(reader, policy):
    root = reader.root_object
    names = root["/Names"] if "/Names" in root else {}
    if (any(k in root for k in ("/AA", "/AF", "/AcroForm", "/Collection"))
            or "/JavaScript" in names or "/EmbeddedFiles" in names
            or ("/OpenAction" in root and isinstance(root["/OpenAction"], dict))):
        raise Reject("interactive_pdf")
    removed = 0
    for page in reader.pages:
        if "/AA" in page or "/AF" in page:
            raise Reject("interactive_pdf")
        for ref in page.annotations or ():
            annotation = ref.get_object()
            if annotation.get("/Subtype") == "/Redact":
                raise Reject("hidden_pdf_text")
            if (annotation.get("/Subtype") in ("/FileAttachment", "/RichMedia", "/Sound", "/Movie")
                    or "/AA" in annotation or "/FS" in annotation):
                raise Reject("interactive_pdf")
            if "/A" in annotation and annotation["/A"].get("/S") not in ("/URI", "/GoTo"):
                raise Reject("interactive_pdf")
            if annotation.get("/Subtype") != "/Link" and policy.unsupported_content != "strip":
                raise Reject("unsupported_annotation")
            removed += 1
    return removed


def read(source: Path, ext: str, policy: Policy) -> Document:
    try:
        with source.open("rb") as stream:
            reader = PdfReader(stream, strict=True)
            if reader.is_encrypted:
                raise Reject("encrypted_pdf")
            return _extract(reader, policy)
    except Image.DecompressionBombError:
        raise Reject("image_too_large", 413) from None
    except (PyPdfError, OSError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError):
        raise Reject("invalid_pdf") from None


def _extract(reader, policy):
    if len(reader.pages) > policy.max_elements:
        raise Reject("too_many_pages", 413)
    removed = _check_features(reader, policy)
    pages, texts = [], []
    image_count = expanded = chars = 0
    for page in reader.pages:
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        if not (0 < w <= 14400 and 0 < h <= 14400):
            raise Reject("invalid_page_size")
        result = _Page(w, h)
        visibility = _Visibility(w, h)
        resources = page["/Resources"] if "/Resources" in page else {}
        objects = resources["/XObject"] if "/XObject" in resources else {}
        for ref in objects.values():
            if ref.get_object().get("/Subtype") != "/Image":
                raise Reject("unsupported_pdf_object")
        content = page.get_contents()
        if content is not None:
            expanded += len(content.get_data())
            if expanded > policy.max_expanded_bytes:
                raise Reject("pdf_too_large", 413)
        # Index once. Indexing pypdf's virtual image list repeatedly would
        # traverse the same page resources for every occurrence.
        assets = dict(page.images.items())
        image_count += len(assets)
        if image_count > policy.max_elements:
            raise Reject("too_many_images", 413)
        if assets and policy.images == "block":
            raise Reject("images_blocked")
        rendered = {}
        inline = 0

        def capture_text(text, cm, tm, font, size):
            if text.strip():
                visibility.text(text, cm, tm, size)
                x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
                y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
                if 0 <= x < w and 0 <= y < h and 0 < size <= h:
                    result.positions.append((x, y, size))

        def capture_object(op, args, cm, tm):
            nonlocal removed, expanded, inline
            visibility.command(op, args, cm)
            if op in _DRAWING:
                # Never copy paths. Even text may be represented as outlines.
                removed += 1
                return
            if op in _STATIC:
                return
            if op not in (b"Do", b"INLINE IMAGE"):
                if policy.unsupported_content != "strip":
                    raise Reject("unsupported_pdf_command")
                removed += 1
                return
            if op == b"INLINE IMAGE":
                name = f"~{inline}~"
                inline += 1
            else:
                name = args[0]
            if name not in assets:
                raise Reject("missing_pdf_image")
            if policy.images == "strip":
                return
            if len(result.images) >= policy.max_elements or not all(math.isfinite(v) for v in cm):
                raise Reject("pdf_image_limit", 413)
            # ReportLab decodes each placement, even when the PNG is shared.
            image = assets[name]
            expanded += int(image.width) * int(image.height) * 4
            if expanded > policy.max_expanded_bytes:
                raise Reject("pdf_image_limit", 413)
            if name not in rendered:
                pixels = image.image
                if pixels is None or pixels.size != (image.width, image.height):
                    raise Reject("invalid_pdf_image")
                clean = pixels.convert("RGBA" if pixels.has_transparency_data else "RGB")
                clean.info.clear()
                data = BytesIO()
                clean.save(data, format="PNG")
                rendered[name] = data.getvalue()
            result.images.append((tuple(cm), rendered[name]))

        text = page.extract_text(visitor_text=capture_text, visitor_operand_before=capture_object)
        removed += len(assets) - len(rendered)
        chars += len(text)
        if chars > policy.max_chars:
            raise Reject("too_much_text", 413)
        if "\ufffd" in text:
            raise Reject("unreadable_pdf")
        pages.append(result)
        texts.append(text)
    if not any(t.strip() for t in texts) and not any(p.images for p in pages):
        raise Reject("empty_pdf")
    return Document(texts, lambda values, output: _write(pages, values, output), image_count, removed)
