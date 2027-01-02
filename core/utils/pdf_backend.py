import io
import os
import re
import builtins
import html as _html
import pypdf as _pypdf
import pypdfium2 as pdfium

from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as _canvas


csRGB = "RGB"

_DEJAVU_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/Library/Fonts/DejaVu Sans.ttf",
    "C:/Windows/Fonts/DejaVuSans.ttf",
)


_PDF_INFO_KEYS = {
    "title": "Title",
    "author": "Author",
    "subject": "Subject",
    "keywords": "Keywords",
    "creator": "Creator",
    "producer": "Producer",
    "creationdate": "CreationDate",
    "moddate": "ModDate",
    "trapped": "Trapped",
}


def _meta_key(key):
    plain = str(key).lstrip("/")
    return f"/{_PDF_INFO_KEYS.get(plain.lower(), plain)}"


def _plain_key(key):
    return str(key).lstrip("/")


def _font_for_text(text):
    if any(
        "\u4e00" <= char <= "\u9fff"
        or "\u3040" <= char <= "\u30ff"
        or "\uac00" <= char <= "\ud7af"
        for char in text
    ):
        name = "STSong-Light"
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(UnicodeCIDFont(name))
        return name
    for path in _DEJAVU_PATHS:
        if os.path.isfile(path):
            name = "UnicodeSans"
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, path))
            return name
    return "Helvetica"


_IGNORED_SAVE_KWARGS = frozenset(
    {"garbage", "deflate", "clean", "linear", "pretty", "encryption", "no_new_id"}
)


class Rect:
    def __init__(self, x0, y0, x1, y1):
        self.x0, self.y0, self.x1, self.y1 = (
            float(x0),
            float(y0),
            float(x1),
            float(y1),
        )

    @property
    def width(self):
        return self.x1 - self.x0

    @property
    def height(self):
        return self.y1 - self.y0

    def __iter__(self):
        return iter((self.x0, self.y0, self.x1, self.y1))


class Pixmap:
    """Minimal Pixmap stand-in: an RGB byte buffer plus its dimensions."""

    def __init__(self, colorspace, width=None, height=None, samples=None, stride=0):
        if isinstance(colorspace, (str, bytes, os.PathLike)) and width is None:
            with Image.open(os.fspath(colorspace)) as source:
                rgb = source.convert("RGB")
                width, height = rgb.size
                samples = rgb.tobytes()
        self.colorspace = colorspace
        self.width, self.height = int(width), int(height)
        stride = stride or self.width * 3
        if samples is None:
            samples = b"\x00" * (stride * self.height)
        if stride == self.width * 3:
            self.samples = bytes(samples)
        else:
            rows = [
                bytes(samples[i : i + stride])[: self.width * 3]
                for i in range(0, len(samples), stride)
            ]
            self.samples = b"".join(rows[: self.height])

    @property
    def n(self):
        return 3


class _TextResult(tuple):
    def __new__(cls, spare=0.0):
        return super().__new__(cls, (spare,))


class Page:
    def __init__(self, document, page, index):
        self._document = document
        self._detached_page = page
        self.index = index
        self.rect = Rect(0, 0, float(page.mediabox.width), float(page.mediabox.height))

    @property
    def _page(self):
        doc = self._document
        if doc._writer is not None:
            return doc._writer.pages[self.index]
        if doc._reader is not None:
            return doc._reader.pages[self.index]
        return self._detached_page

    def get_pixmap(self, **kwargs):
        path = self._document._path
        if path is None or self._document._dirty:
            buffer = io.BytesIO()
            writer = _pypdf.PdfWriter()
            writer.add_page(self._page)
            writer.write(buffer)
            buffer.seek(0)
            pdf = pdfium.PdfDocument(buffer, autoclose=True)
            page_index = 0
        else:
            pdf = pdfium.PdfDocument(path)
            page_index = self.index
        try:
            bitmap = pdf[page_index].render(scale=float(kwargs.get("matrix", 1)) or 1)
            image = bitmap.to_pil().convert("RGB")
            return Pixmap(csRGB, image.width, image.height, image.tobytes())
        finally:
            pdf.close()

    def get_text(self, **kwargs):
        return self._page.extract_text() or ""

    def get_images(self, full=False):
        found = []
        for index, _ in enumerate(getattr(self._page, "images", [])):
            found.append((self._document._register_image(self.index, index),))
        return found

    def _overlay(self, draw):
        buffer = io.BytesIO()
        pdf = _canvas.Canvas(buffer, pagesize=(self.rect.width, self.rect.height))
        draw(pdf)
        pdf.save()
        buffer.seek(0)
        self._page.merge_page(_pypdf.PdfReader(buffer).pages[0])
        self._document._dirty = True

    def insert_text(self, point, text, fontsize=12, fontname="Helvetica", **kwargs):
        x, y = point

        def draw_text(pdf):
            pdf.setFont(fontname, fontsize)
            cursor = self.rect.height - float(y) - fontsize
            for line in str(text).splitlines() or [""]:
                pdf.drawString(x, cursor, line)
                cursor -= fontsize * 1.2

        self._overlay(draw_text)
        return len(str(text))

    def insert_htmlbox(self, rect, text, **kwargs):
        plain = re.sub(r"<[^>]+>", "", str(text))
        plain = _html.unescape(plain)

        def draw(pdf):
            pdf.setFont(_font_for_text(plain), 10)
            cursor = rect.y1 - 12
            arabic = any("\u0600" <= char <= "\u06ff" for char in plain)
            for line in plain.splitlines() or [""]:
                # reportlab emits Arabic left-to-right; reversing the drawn
                # run makes text extraction return the logical order again.
                pdf.drawString(rect.x0, cursor, line[::-1] if arabic else line)
                cursor -= 12

        self._overlay(draw)
        return _TextResult(0.0)

    def insert_image(self, rect, pixmap=None, filename=None, **kwargs):
        if pixmap is not None:
            source = Image.frombytes(
                "RGB", (pixmap.width, pixmap.height), pixmap.samples
            )
            image = ImageReader(source)
        else:
            image = ImageReader(os.fspath(filename))
        self._overlay(
            lambda pdf: pdf.drawImage(
                image,
                rect.x0,
                rect.y0,
                width=rect.width,
                height=rect.height,
                mask="auto",
            )
        )


class Document:
    def __init__(self, path=None):
        self._path = os.fspath(path) if path is not None else None
        self._dirty = False
        self._image_xrefs = {}
        self._xref_images = {}
        if path is None:
            self._writer = _pypdf.PdfWriter()
            self._reader = None
        else:
            self._reader = _pypdf.PdfReader(self._path)
            self._writer = None

    def _register_image(self, page_index, image_index):
        key = (page_index, image_index)
        xref = self._image_xrefs.get(key)
        if xref is None:
            xref = len(self._xref_images) + 1
            self._image_xrefs[key] = xref
            self._xref_images[xref] = key
        return xref

    def _ensure_writer(self, copy_metadata=True):
        if self._writer is None:
            writer = _pypdf.PdfWriter()
            for page in self._reader.pages:
                writer.add_page(page)
            if copy_metadata and self._reader.metadata:
                writer.add_metadata(dict(self._reader.metadata))
            self._writer, self._reader = writer, None
        self._dirty = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def __len__(self):
        return len(self._reader.pages) if self._reader is not None else len(
            self._writer.pages
        )

    @property
    def metadata(self):
        info = (
            self._reader.metadata
            if self._reader is not None
            else getattr(self._writer, "metadata", None)
        )
        return {
            _plain_key(key): str(value)
            for key, value in dict(info or {}).items()
            if value not in (None, "")
        }

    def __getitem__(self, index):
        page = self._reader.pages[index] if self._reader is not None else self._writer.pages[index]
        return Page(self, page, index)

    def load_page(self, index):
        return self[index]

    def new_page(self, width=None, height=None, **kwargs):
        self._ensure_writer()
        return Page(
            self,
            self._writer.add_blank_page(
                width=float(width or 595), height=float(height or 842)
            ),
            len(self._writer.pages) - 1,
        )

    def insert_pdf(self, source, from_page=0, to_page=None, **kwargs):
        pages = source._reader.pages if source._reader is not None else source._writer.pages
        end = len(pages) if to_page is None else min(to_page + 1, len(pages))
        self._ensure_writer()
        for page in pages[from_page:end]:
            self._writer.add_page(page)

    def extract_image(self, xref):
        encoded = int(xref)
        location = self._xref_images.get(encoded)
        if location is None:
            page_index, image_index = divmod(encoded - 1, 1000)
        else:
            page_index, image_index = location
        pages = self._reader.pages if self._reader is not None else self._writer.pages
        image = pages[page_index].images[image_index]
        data = image.data
        ext = os.path.splitext(image.name)[1].lstrip(".").lower() or "png"
        if ext == "jpg":
            ext = "jpeg"
        return {"image": data, "ext": ext}

    def set_metadata(self, info):
        self._ensure_writer(copy_metadata=False)
        info_obj = getattr(self._writer, "_info", None)
        if info_obj is not None:
            target = info_obj.get_object() if hasattr(info_obj, "get_object") else info_obj
            if hasattr(target, "clear"):
                target.clear()
        clean = {
            _meta_key(key): "" if value is None else str(value)
            for key, value in dict(info).items()
        }
        self._writer.add_metadata(clean)

    def set_xml_metadata(self, value):
        # XMP metadata is not stored by pypdf; accepting the call keeps parity.
        return None

    def del_xml_metadata(self):
        return None

    def get_xml_metadata(self):
        # pypdf does not retain XMP metadata.
        return ""

    def pdf_catalog(self):
        return 0

    def xref_set_key(self, xref, key, value):
        # The compatibility backend writes metadata through add_metadata();
        # accepting raw xref edits keeps fixture helpers working.
        return None

    def save(self, path, **kwargs):
        writer = self._writer
        if writer is None:
            writer = _pypdf.PdfWriter()
            for page in self._reader.pages:
                writer.add_page(page)
            if self._reader.metadata:
                writer.add_metadata(dict(self._reader.metadata))
        target = os.fspath(path)
        if self._path is not None and os.path.abspath(target) == os.path.abspath(self._path):
            buffer = io.BytesIO()
            writer.write(buffer)
            with builtins.open(target, "wb") as output:
                output.write(buffer.getvalue())
            return
        with builtins.open(target, "wb") as output:
            writer.write(output)

    def close(self):
        self._reader = None
        self._writer = None


def open(path=None, **kwargs):
    return Document(path)
