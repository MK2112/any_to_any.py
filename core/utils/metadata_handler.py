import os
import json
import shutil
import hashlib
import builtins
import subprocess

from pathlib import Path
from datetime import datetime
from functools import lru_cache
from PIL import TiffTags, ExifTags, Image, ImageSequence
from PIL.TiffImagePlugin import IFDRational


@lru_cache(maxsize=1)
def _exif_name_to_id() -> dict:
    return {name: tag_id for tag_id, name in ExifTags.TAGS.items()}

_IMG_STRIP_FORMATS = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "png": "PNG",
    "webp": "WEBP",
    "tif": "TIFF",
    "tiff": "TIFF",
    "tga": "TGA",
    "jpeg2000": "JPEG2000",
    "heic": "HEIF",
    "heif": "HEIF",
    "avif": "AVIF",
}

_METADATA_FREE_FORMATS = frozenset({"bmp", "ico", "pcx", "ppm", "pgm", "pbm"})
_IMG_METADATA_FORMATS = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "png": "PNG",
    "webp": "WEBP",
    "tif": "TIFF",
    "tiff": "TIFF",
    "heic": "HEIF",
    "heif": "HEIF",
    "avif": "AVIF",
}
_IMG_TECHNICAL_TAGS = frozenset({"width", "height", "format", "mode"})
_PDF_METADATA_KEYS = (
    "title",
    "author",
    "subject",
    "keywords",
    "creator",
    "producer",
    "creationDate",
    "modDate",
    "trapped",
)
_OOXML_METADATA_KEYS = frozenset(
    {
        "title",
        "author",
        "subject",
        "keywords",
        "comments",
        "category",
        "last_modified_by",
    }
)
_MOVIE_TECHNICAL_TAGS = frozenset(
    {
        "format_name",
        "format_long_name",
        "duration",
        "bit_rate",
        "size",
        "nb_streams",
        "nb_frames",
        "start_time",
        "probe_score",
    }
)
_MOVIE_METADATA_FORMATS = frozenset(
    {
        "mp4",
        "webm",
        "mov",
        "mkv",
        "avi",
        "wmv",
        "flv",
        "m2ts",
        "3gp",
        "3g2",
        "mjpeg",
        "asf",
        "vob",
        "ts",
        "raw",
        "mpg",
        "mxf",
        "drc",
        "swf",
        "f4v",
        "m4v",
        "mts",
        "m2v",
        "yuv",
        "wtv",
        "apng",
        "ivf",
    }
)
_EMPTY_PDF_METADATA = {
    "title": "",
    "author": "",
    "subject": "",
    "keywords": "",
    "creator": "",
    "producer": "",
    "creationDate": "",
    "modDate": "",
    "trapped": "",
}
_OOXML_EMPTY_PARTS = {
    "docProps/core.xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        "<cp:coreProperties "
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"/>'
    ).encode("utf-8"),
    "docProps/app.xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"/>'
    ).encode("utf-8"),
    "docProps/custom.xml": (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"/>'
    ).encode("utf-8"),
}

_COMMON_AUDIO_TAGS = ("title", "artist", "album", "date")
_ID3_COMMON_FRAMES = {
    "title": "TIT2",
    "artist": "TPE1",
    "album": "TALB",
    "date": "TDRC",
}
_AUDIO_TAG_ALIASES = {
    "author": "artist",
    "wm/albumtitle": "album",
    "wm/year": "date",
    "\xa9nam": "title",
    "\xa9art": "artist",
    "\xa9alb": "album",
    "\xa9day": "date",
}


def _ffmpeg_executable() -> str:
    try:
        from core.utils.format_capabilities import _ffmpeg_executable as _resolve

        return _resolve() or "ffmpeg"
    except Exception:
        return "ffmpeg"


def _read_audio_tags(file_path: str) -> dict:
    tags = {}
    try:
        from tinytag import TinyTag

        tag = TinyTag.get(file_path)
        for name in ("title", "artist", "album", "year"):
            value = getattr(tag, name, None)
            if value:
                tags["date" if name == "year" else name] = str(value)
    except Exception:
        pass
    probe = shutil.which("ffprobe")
    if probe is not None:
        try:
            result = subprocess.run(
                [probe, "-v", "error", "-show_format", "-of", "json", file_path],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0:
                info = json.loads(result.stdout or "{}").get("format") or {}
                for key, value in (info.get("tags") or {}).items():
                    name = _AUDIO_TAG_ALIASES.get(str(key).lower(), str(key).lower())
                    if not tags.get(name):
                        tags[name] = str(value)
        except Exception:
            pass
    return tags


def _id3_frame(frame_id: str, text: str) -> bytes:
    payload = b"\x03" + str(text).encode("utf-8")
    return frame_id.encode("ascii") + len(payload).to_bytes(4, "big") + b"\x00\x00" + payload


def _wav_id3_chunk(common: dict, custom: dict) -> bytes:
    frames = b"".join(_id3_frame(_ID3_COMMON_FRAMES[key], value) for key, value in common.items())
    for key, value in custom.items():
        desc = str(key).encode("utf-8")
        payload = b"\x03" + desc + b"\x00" + str(value).encode("utf-8")
        frames += b"TXXX" + len(payload).to_bytes(4, "big") + b"\x00\x00" + payload
    if not frames:
        return b""
    size = len(frames)
    synchsafe = bytes(
        ((size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F)
    )
    tag = b"ID3\x04\x00\x00" + synchsafe + frames
    return b"id3 " + len(tag).to_bytes(4, "little") + tag + (b"\x00" if len(tag) % 2 else b"")


def _insert_wav_id3(file_path: str, common: dict, custom: dict) -> None:
    chunk = _wav_id3_chunk(common, custom)
    if not chunk:
        return
    with builtins.open(file_path, "rb") as source:
        data = source.read()
    if not data.startswith(b"RIFF") or data[8:12] != b"WAVE":
        return
    size = len(data) - 8 + len(chunk)
    updated = data[:4] + size.to_bytes(4, "little") + data[8:12] + chunk + data[12:]
    with builtins.open(file_path, "wb") as target:
        target.write(updated)


def _mp4_atom(kind: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + kind + payload


def _insert_mp4_custom_tags(file_path: str, custom: dict) -> None:
    if not custom:
        return
    entries = []
    for key, value in custom.items():
        payload = b"\x00\x00\x00\x01" + b"\x00\x00\x00\x00" + str(value).encode("utf-8")
        entries.append(
            _mp4_atom(
                b"----",
                _mp4_atom(b"mean", b"\x00\x00\x00\x00com.apple.iTunes")
                + _mp4_atom(b"name", b"\x00\x00\x00\x00" + str(key).encode("utf-8"))
                + _mp4_atom(b"data", payload),
            )
        )
    extra = b"".join(entries)

    def _read_box(position, end):
        if position + 8 > end:
            return None, None, None
        size = int.from_bytes(data[position : position + 4], "big")
        kind = bytes(data[position + 4 : position + 8])
        header = 8
        if size == 0:
            size = end - position
        elif size == 1:
            if position + 16 > end:
                return None, None, None
            size = int.from_bytes(data[position + 8 : position + 16], "big")
            header = 16
        if size < header or position + size > end:
            return None, None, None
        return size, kind, header

    def find_ilst(start, end, path):
        position = start
        while position + 8 <= end:
            size, kind, header = _read_box(position, end)
            if size is None:
                return None
            if header == 8:
                chain = path + [(position, size)]
                if kind == b"ilst":
                    return chain
                if kind in (b"moov", b"udta", b"meta"):
                    child_start = position + header + (4 if kind == b"meta" else 0)
                    found = find_ilst(child_start, position + size, chain)
                    if found:
                        return found
            position += size
        return None

    with builtins.open(file_path, "rb") as source:
        data = bytearray(source.read())
    chain = find_ilst(0, len(data), [])
    if chain:
        insert_at = chain[-1][0] + chain[-1][1]
        data[insert_at:insert_at] = extra
        for position, size in chain:
            data[position : position + 4] = (size + len(extra)).to_bytes(4, "big")
    else:
        udta = _mp4_atom(
            b"udta", _mp4_atom(b"meta", b"\x00\x00\x00\x00" + _mp4_atom(b"ilst", extra))
        )
        position = 0
        while position + 8 <= len(data):
            size, kind, header = _read_box(position, len(data))
            if size is None:
                break
            if kind == b"moov" and header == 8:
                payload = bytes(data[position + 8 : position + size]) + udta
                replacement = _mp4_atom(b"moov", payload)
                data[position : position + size] = replacement
                break
            position += size
    with builtins.open(file_path, "wb") as target:
        target.write(data)


def _write_audio_tags(file_path: str, file_ext: str, common: dict, custom: dict) -> bool:
    extension = Path(file_path).suffix or ".bin"
    tmp_path = f"{os.path.splitext(file_path)[0]}.tags{extension}"
    command = [
        _ffmpeg_executable(),
        "-y",
        "-v",
        "error",
        "-i",
        file_path,
        "-map",
        "0",
        "-c",
        "copy",
    ]
    for key, value in list(common.items()) + list(custom.items()):
        command.extend(["-metadata", f"{key}={value}"])
    command.append(tmp_path)
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            return False
        os.replace(tmp_path, file_path)
        if file_ext in ("wav", "aiff"):
            _insert_wav_id3(file_path, common, custom)
        if file_ext in ("m4a", "m4b"):
            _insert_mp4_custom_tags(file_path, custom)
        return True
    except Exception:
        return False
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _strip_audio_tags(file_path: str) -> bool:
    extension = Path(file_path).suffix or ".bin"
    tmp_path = f"{os.path.splitext(file_path)[0]}.stripped{extension}"
    try:
        result = subprocess.run(
            [
                _ffmpeg_executable(),
                "-y",
                "-v",
                "error",
                "-i",
                file_path,
                "-map",
                "0",
                "-c",
                "copy",
                "-map_metadata",
                "-1",
                tmp_path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            return False
        os.replace(tmp_path, file_path)
        return True
    except Exception:
        return False
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class MetadataHandler:
    def __init__(self, event_logger, locale: str = "English"):
        self.event_logger = event_logger
        self.locale = locale
        self.metadata_dir = None

    def set_metadata_dir(self, output_dir: str) -> None:
        self.metadata_dir = os.path.join(output_dir, ".metadata")
        os.makedirs(self.metadata_dir, exist_ok=True)

    def extract_audio_metadata(self, file_path: str) -> dict:
        metadata = {
            "format": "audio",
            "extracted_at": datetime.now().isoformat(),
            "tags": {},
        }

        try:
            from moviepy import AudioFileClip

            audio = None
            try:
                audio = AudioFileClip(file_path)
                metadata["tags"]["duration"] = float(audio.duration)
                metadata["tags"]["fps"] = int(audio.fps) if audio.fps else 48000
                metadata["tags"]["nchannels"] = (
                    audio.nchannels if hasattr(audio, "nchannels") else 2
                )
            finally:
                if audio is not None:
                    audio.close()

            metadata["tags"].update(_read_audio_tags(file_path))

        except Exception as e:
            self.event_logger.debug(
                f"Could not extract audio metadata from {file_path}: {e}"
            )

        return metadata

    def extract_image_metadata(self, file_path: str) -> dict:
        metadata = {
            "format": "image",
            "extracted_at": datetime.now().isoformat(),
            "tags": {},
        }

        try:
            from PIL import Image
            from PIL.ExifTags import TAGS

            with Image.open(file_path) as img:
                metadata["tags"]["width"] = img.width
                metadata["tags"]["height"] = img.height
                metadata["tags"]["format"] = img.format
                metadata["tags"]["mode"] = img.mode

                exif_data = img.getexif() if hasattr(img, "getexif") else None
                if exif_data is not None:
                    for tag_id, value in exif_data.items():
                        tag_name = TAGS.get(tag_id, tag_id)
                        try:
                            metadata["tags"][tag_name] = _json_safe_tag_value(
                                value
                            )
                        except Exception:
                            pass

        except Exception as e:
            self.event_logger.debug(
                f"Could not extract image metadata from {file_path}: {e}"
            )

        return metadata

    def extract_document_metadata(self, file_path: str) -> dict:
        metadata = {
            "format": "document",
            "extracted_at": datetime.now().isoformat(),
            "tags": {},
        }

        try:
            stat_info = os.stat(file_path)
            metadata["tags"]["created"] = datetime.fromtimestamp(
                stat_info.st_ctime
            ).isoformat()
            metadata["tags"]["modified"] = datetime.fromtimestamp(
                stat_info.st_mtime
            ).isoformat()
            metadata["tags"]["size"] = stat_info.st_size
            file_ext = Path(file_path).suffix.lower().lstrip(".")
            if file_ext == "pdf":
                try:
                    from core.utils import pdf_backend as pypdf

                    doc = pypdf.open(file_path)
                    try:
                        metadata["tags"]["pages"] = len(doc)
                        if doc.metadata:
                            for key, value in doc.metadata.items():
                                if value:
                                    metadata["tags"][key] = str(value)
                    finally:
                        doc.close()
                except Exception as e:
                    self.event_logger.debug(f"Could not extract PDF metadata: {e}")

            elif file_ext == "docx":
                try:
                    from docx import Document

                    doc = Document(file_path)
                    core_props = doc.core_properties
                    metadata["tags"]["title"] = core_props.title or ""
                    metadata["tags"]["author"] = core_props.author or ""
                    metadata["tags"]["subject"] = core_props.subject or ""
                    metadata["tags"]["keywords"] = core_props.keywords or ""
                except Exception as e:
                    self.event_logger.debug(f"Could not extract DOCX metadata: {e}")

            elif file_ext == "pptx":
                try:
                    from pptx import Presentation

                    prs = Presentation(file_path)
                    core_props = prs.core_properties
                    metadata["tags"]["title"] = core_props.title or ""
                    metadata["tags"]["author"] = core_props.author or ""
                    metadata["tags"]["subject"] = core_props.subject or ""
                    metadata["tags"]["slides"] = len(prs.slides)
                except Exception as e:
                    self.event_logger.debug(f"Could not extract PPTX metadata: {e}")

        except Exception as e:
            self.event_logger.debug(
                f"Could not extract document metadata from {file_path}: {e}"
            )

        return metadata

    def extract_movie_metadata(self, file_path: str) -> dict:
        metadata = {
            "format": "movie",
            "extracted_at": datetime.now().isoformat(),
            "tags": {},
        }
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    file_path,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "ffprobe failed")
            info = json.loads(result.stdout or "{}").get("format") or {}
            for key in ("format_name", "duration", "bit_rate", "size", "nb_streams"):
                if info.get(key) is not None:
                    metadata["tags"][key] = info[key]
            for key, value in (info.get("tags") or {}).items():
                metadata["tags"][str(key).lower()] = str(value)
        except FileNotFoundError:
            self.event_logger.debug(
                f"ffprobe not found, could not extract movie metadata from {file_path}"
            )
        except Exception as e:
            self.event_logger.debug(
                f"Could not extract movie metadata from {file_path}: {e}"
            )
        return metadata

    def extract_metadata(self, file_path: str, file_type: str) -> dict:
        extractor = {
            "audio": self.extract_audio_metadata,
            "image": self.extract_image_metadata,
            "document": self.extract_document_metadata,
            "movie": self.extract_movie_metadata,
        }.get(file_type)
        if extractor is not None:
            return extractor(file_path)
        return {
            "format": file_type,
            "extracted_at": datetime.now().isoformat(),
            "tags": {},
        }

    def save_metadata(
        self, file_path: str, metadata: dict, output_file_path: str
    ) -> str:
        if self.metadata_dir is None:
            return None
        output_path = Path(output_file_path)
        path_key = hashlib.sha1(
            (
                os.path.abspath(file_path)
                + "|"
                + os.path.abspath(output_file_path)
            ).encode("utf-8", "replace")
        ).hexdigest()[:8]
        metadata_file = os.path.join(
            self.metadata_dir,
            f"{output_path.stem}.{output_path.suffix.lstrip('.')}.{path_key}.metadata.json",
        )

        try:
            with open(metadata_file, "w", encoding="utf-8") as f:
                json.dump(metadata, f, indent=2, ensure_ascii=False)
            return metadata_file
        except Exception as e:
            self.event_logger.debug(f"Could not save metadata to {metadata_file}: {e}")
            return None

    def add_custom_tags(self, metadata: dict, custom_tags: dict) -> dict:
        if "custom_tags" not in metadata:
            metadata["custom_tags"] = {}
        metadata["custom_tags"].update(custom_tags)
        return metadata

    def parse_custom_tags(self, tag_args: list) -> dict:
        custom_tags = {}
        if tag_args:
            for tag in tag_args:
                if ":" in tag:
                    key, value = tag.split(":", 1)
                    custom_tags[key.strip()] = value.strip()
        return custom_tags

    def load_metadata(self, metadata_file: str) -> dict:
        try:
            with open(metadata_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            self.event_logger.debug(
                f"Could not load metadata from {metadata_file}: {e}"
            )
            return {}

    def apply_metadata_to_file(self, output_file: str, metadata: dict) -> bool:
        file_ext = Path(output_file).suffix.lower().lstrip(".")
        tags = metadata.get("tags") or {}
        custom = metadata.get("custom_tags") or {}
        if not tags and not custom:
            return False

        try:
            if file_ext in _IMG_METADATA_FORMATS:
                return _apply_image_metadata(output_file, tags, custom)
            if file_ext in ("pdf", "docx", "pptx"):
                return _apply_document_metadata(output_file, tags, custom)
            if metadata.get("format") == "movie" or (
                metadata.get("format") not in {"audio", "image", "document"}
                and file_ext in _MOVIE_METADATA_FORMATS
            ):
                return _apply_movie_metadata(output_file, tags, custom)

            common = {
                key: value
                for key, value in tags.items()
                if key in _COMMON_AUDIO_TAGS
            }
            if not common and not custom:
                return False

            handler = {
                "mp3": _apply_id3_tags,
                "wav": _apply_id3_tags,
                "aiff": _apply_id3_tags,
                "flac": _apply_vorbis_tags,
                "ogg": _apply_vorbis_tags,
                "oga": _apply_vorbis_tags,
                "opus": _apply_vorbis_tags,
                "spx": _apply_vorbis_tags,
                "m4a": _apply_mp4_tags,
                "m4b": _apply_mp4_tags,
                "wma": _apply_asf_tags,
            }.get(file_ext)

            if handler is not None:
                return handler(output_file, file_ext, common, custom)

            category = metadata.get("format")
            if category == "image":
                return _apply_image_metadata(output_file, tags)
            if category == "document":
                return _apply_document_metadata(output_file, tags)
        except Exception as e:
            self.event_logger.debug(f"Could not apply tags to {output_file}: {e}")
            return False

        return False

    def strip_metadata(self, file_path: str, file_type: str) -> bool:
        try:
            if file_type == "audio":
                return _strip_audio_tags(file_path)
            elif file_type == "image":
                return self._strip_image_metadata(file_path)
            elif file_type == "document":
                return self._strip_document_metadata(file_path)
            elif file_type == "movie":
                return self._strip_movie_metadata(file_path)

        except Exception as e:
            self.event_logger.debug(f"Could not strip metadata from {file_path}: {e}")
            return False

        self.event_logger.warning(
            f"[!] Metadata stripping is not supported for '{file_type}': {file_path}"
        )
        return False

    def _strip_document_metadata(self, file_path: str) -> bool:
        file_ext = Path(file_path).suffix.lower().lstrip(".")
        if file_ext == "pdf":
            return self._strip_pdf_metadata(file_path)
        if file_ext in ("docx", "pptx"):
            return self._strip_ooxml_metadata(file_path)
        return False

    def _strip_pdf_metadata(self, file_path: str) -> bool:
        tmp_path = f"{file_path}.strip.tmp"
        try:
            from core.utils import pdf_backend as pypdf

            doc = pypdf.open(file_path)
            try:
                doc.set_metadata(dict(_EMPTY_PDF_METADATA))
                if hasattr(doc, "del_xml_metadata"):
                    doc.del_xml_metadata()
                else:
                    doc.set_xml_metadata("")
                doc.save(tmp_path, garbage=4, deflate=True)
            finally:
                doc.close()
            os.replace(tmp_path, file_path)
            return True
        except Exception as e:
            self.event_logger.debug(
                f"Could not strip PDF metadata from {file_path}: {e}"
            )
            return False
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _strip_ooxml_metadata(self, file_path: str) -> bool:
        import zipfile

        tmp_path = f"{file_path}.strip.tmp"
        try:
            with (
                zipfile.ZipFile(file_path, "r") as src,
                zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as dst,
            ):
                dst.comment = src.comment
                for item in src.infolist():
                    data = src.read(item)
                    data = _OOXML_EMPTY_PARTS.get(item.filename, data)
                    entry = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                    entry.compress_type = item.compress_type
                    entry.external_attr = item.external_attr
                    entry.create_system = item.create_system
                    dst.writestr(entry, data)
            os.replace(tmp_path, file_path)
            return True
        except Exception as e:
            self.event_logger.debug(
                f"Could not strip document metadata from {file_path}: {e}"
            )
            return False
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _strip_image_metadata(self, file_path: str) -> bool:
        try:
            from PIL import Image

            file_ext = Path(file_path).suffix.lower().lstrip(".")
            if file_ext == "gif":
                return self._strip_gif_metadata(file_path)
            if file_ext in _METADATA_FREE_FORMATS:
                return True
            save_format = _IMG_STRIP_FORMATS.get(file_ext)
            if save_format is None:
                return False

            tmp_path = f"{file_path}.strip.tmp"
            try:
                with Image.open(file_path) as img:
                    if save_format == "JPEG" and img.mode not in (
                        "L",
                        "RGB",
                        "CMYK",
                        "YCbCr",
                    ):
                        img = img.convert("RGB")
                    save_kwargs = _image_save_quality(save_format, file_path)
                    base = img
                    if getattr(img, "n_frames", 1) > 1:
                        frames = [
                            frame.copy() for frame in ImageSequence.Iterator(img)
                        ]
                        base = frames[0]
                        save_kwargs["save_all"] = True
                        save_kwargs["append_images"] = frames[1:]
                        durations = [f.info.get("duration") for f in frames]
                        if any(d is not None for d in durations):
                            save_kwargs["duration"] = [d or 0 for d in durations]
                        for key in ("loop", "disposal", "transparency"):
                            if key in img.info:
                                save_kwargs[key] = img.info[key]
                    try:
                        base.save(tmp_path, save_format, **save_kwargs)
                    except (OSError, ValueError, KeyError):
                        base.convert("RGB").save(
                            tmp_path, save_format, **save_kwargs
                        )
                os.replace(tmp_path, file_path)
                return True
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
        except Exception as e:
            self.event_logger.debug(
                f"Could not strip image metadata from {file_path}: {e}"
            )
            return False

    def _strip_gif_metadata(self, file_path: str) -> bool:
        # gif metadata is in extension blocks,
        # can be dropped without touching pixel data
        try:
            with open(file_path, "rb") as fh:
                data = fh.read()
        except OSError:
            return False
        cleaned = _drop_gif_metadata_blocks(data)
        if cleaned is None:
            return False
        if cleaned == data:
            return True
        tmp_path = f"{file_path}.strip.tmp"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(cleaned)
            os.replace(tmp_path, file_path)
            return True
        except OSError:
            return False
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _strip_movie_metadata(self, file_path: str) -> bool:
        file_ext = Path(file_path).suffix
        if not file_ext:
            return False
        tmp_path = f"{file_path}.strip{file_ext}"
        cmd = [
            _ffmpeg_command(),
            "-y",
            "-i",
            file_path,
            "-map",
            "0",
            "-map_metadata",
            "-1",
            "-map_metadata:s",
            "-1",
            "-c",
            "copy",
            "-fflags",
            "+bitexact",
            tmp_path,
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=300, check=False
            )
            if result.returncode != 0 or not os.path.isfile(tmp_path):
                detail = (result.stderr or "").strip().splitlines()
                self.event_logger.warning(
                    f"[!] Could not strip metadata from {file_path}: "
                    f"{detail[-1] if detail else 'ffmpeg failed'}"
                )
                return False
            os.replace(tmp_path, file_path)
            return True
        except FileNotFoundError:
            self.event_logger.warning(
                f"[!] ffmpeg not found, could not strip metadata from {file_path}"
            )
            return False
        except Exception as e:
            self.event_logger.warning(
                f"[!] Could not strip metadata from {file_path}: {e}"
            )
            return False
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


def _gif_sub_block_end(data: bytes, start: int) -> int:
    # Return idx of first byte after gif sub-blocks starting at start
    pos = start
    length = len(data)
    while pos < length:
        size = data[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size
    return -1


def _drop_gif_metadata_blocks(data: bytes) -> bytes | None:
    # Drop gif extension blocks from gif data
    if not data.startswith(b"GIF8") or len(data) < 13:
        return None

    flags = data[10]
    pos = 13
    if flags & 0x80:
        pos += 3 * (1 << ((flags & 0x07) + 1))
    if pos > len(data):
        return None

    cleaned = bytearray(data[:pos])
    while pos < len(data):
        block_type = data[pos]
        if block_type == 0x3B:
            cleaned += data[pos:]
            return bytes(cleaned)
        if block_type == 0x21:
            if pos + 1 >= len(data):
                return None
            label = data[pos + 1]
            end = _gif_sub_block_end(data, pos + 2)
            if end < 0:
                return None
            if label in (0x01, 0xFE):
                pos = end
                continue
            if label == 0xFF:
                if data[pos + 3 : pos + 14] == b"XMP DataXMP":
                    pos = end
                    continue
            cleaned += data[pos:end]
            pos = end
            continue
        if block_type == 0x2C:
            if pos + 10 > len(data):
                return None
            packed = data[pos + 9]
            end = pos + 10
            if packed & 0x80:
                end += 3 * (1 << ((packed & 0x07) + 1))
            if end >= len(data):
                return None
            end = _gif_sub_block_end(data, end + 1)
            if end < 0:
                return None
            cleaned += data[pos:end]
            pos = end
            continue
        return None
    return None


def _ffmpeg_command() -> str:
    # Prefer the system ffmpeg, fall back to bundled imageio-ffmpeg binary
    try:
        from core.utils.format_capabilities import _ffmpeg_executable

        return _ffmpeg_executable() or "ffmpeg"
    except Exception:
        return "ffmpeg"


def _json_safe_tag_value(value):
    if isinstance(value, bytes):
        return str(value)
    if isinstance(value, (tuple, list)):
        return [_json_safe_tag_value(item) for item in value]
    if isinstance(value, IFDRational):
        return [int(value.numerator), int(value.denominator)]
    if isinstance(value, (int, float, str)):
        return value
    return str(value)


def _webp_is_lossless(file_path: str) -> bool:
    try:
        with open(file_path, "rb") as fh:
            header = fh.read(12)
            if header[:4] != b"RIFF" or header[8:12] != b"WEBP":
                return False
            while True:
                chunk = fh.read(8)
                if len(chunk) < 8:
                    return False
                fourcc = chunk[:4]
                size = int.from_bytes(chunk[4:], "little")
                if fourcc == b"VP8L":
                    return True
                if fourcc == b"VP8 ":
                    return False
                if fourcc == b"ANMF":
                    body = fh.read(size)
                    lossless = body.find(b"VP8L")
                    lossy = body.find(b"VP8 ")
                    return lossless != -1 and (lossy == -1 or lossless < lossy)
                fh.seek(size + (size & 1), 1)
    except OSError:
        return False


def _image_save_quality(save_format: str, file_path: str) -> dict:
    if save_format == "JPEG":
        return {"quality": "keep"}
    if save_format == "WEBP":
        if _webp_is_lossless(file_path):
            return {"lossless": True}
        return {"quality": 95}
    if save_format in ("HEIF", "AVIF"):
        return {"quality": 95}
    return {}


def _exif_value(value, tag_id: int):
    info = TiffTags.TAGS_V2.get(tag_id)
    type_code = info.type if info is not None else None
    if type_code is None:
        if isinstance(value, IFDRational):
            type_code = 5
        elif (
            isinstance(value, (tuple, list))
            and len(value) == 2
            and all(
                isinstance(item, int) and not isinstance(item, bool)
                for item in value
            )
        ):
            type_code = 5
        else:
            type_code = 2

    if type_code == 2:
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value)
    if type_code in (1, 3, 4, 6, 8, 9):
        try:
            return int(str(value))
        except (TypeError, ValueError):
            try:
                return int(float(str(value)))
            except (TypeError, ValueError):
                return None
    if type_code in (5, 10):
        if isinstance(value, IFDRational):
            return IFDRational(value.numerator, value.denominator)
        if isinstance(value, (tuple, list)) and len(value) == 2:
            try:
                return IFDRational(int(value[0]), int(value[1]))
            except (TypeError, ValueError, ZeroDivisionError):
                return None
        text = str(value)
        if "/" in text:
            numerator, denominator = text.split("/", 1)
            try:
                return IFDRational(int(numerator), int(denominator))
            except (TypeError, ValueError, ZeroDivisionError):
                return None
        try:
            return IFDRational(float(text))
        except (TypeError, ValueError, ZeroDivisionError):
            return None
    if type_code in (11, 12):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if type_code == 7:
        if isinstance(value, bytes):
            return value
        text = str(value)
        if text.startswith("b'") and text.endswith("'"):
            return text[2:-1].encode("latin-1", "replace")
        return text.encode("utf-8")
    return None


def _build_exif(tags: dict):
    name_to_id = _exif_name_to_id()
    exif = Image.Exif()
    for name, value in tags.items():
        if str(name).lower() in _IMG_TECHNICAL_TAGS:
            continue
        tag_id = name_to_id.get(str(name))
        if tag_id is None:
            try:
                tag_id = int(name)
            except (TypeError, ValueError):
                continue
        if tag_id in (34665, 34853, 40965):
            continue
        converted = _exif_value(value, tag_id)
        if converted is not None:
            exif[tag_id] = converted
    return exif


def _apply_image_metadata(
    file_path: str, tags: dict, custom: dict | None = None
) -> bool:
    from PIL import Image

    file_ext = Path(file_path).suffix.lower().lstrip(".")
    save_format = _IMG_METADATA_FORMATS.get(file_ext)
    if save_format is None:
        return False
    if file_ext in ("heic", "heif", "avif"):
        try:
            import pillow_heif

            pillow_heif.register_heif_opener()
        except ImportError:
            pass

    custom = custom or {}
    exif = _build_exif({**tags, **custom})
    if custom and 37510 not in exif:
        comment = "; ".join(f"{key}={value}" for key, value in custom.items())
        exif[37510] = b"UNICODE\x00" + comment.encode("utf-8")
    if len(exif) == 0:
        return False

    tmp_path = f"{file_path}.meta.tmp"
    try:
        with Image.open(file_path) as img:
            save_kwargs = {"exif": exif.tobytes()}
            save_kwargs.update(_image_save_quality(save_format, file_path))
            if save_format == "JPEG" and img.mode not in (
                "L",
                "RGB",
                "CMYK",
                "YCbCr",
            ):
                img = img.convert("RGB")
            img.save(tmp_path, save_format, **save_kwargs)
        os.replace(tmp_path, file_path)
        return True
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _apply_document_metadata(
    file_path: str, tags: dict, custom: dict | None = None
) -> bool:
    file_ext = Path(file_path).suffix.lower().lstrip(".")
    custom = custom or {}

    if file_ext == "pdf":
        key_map = {key.lower(): key for key in _PDF_METADATA_KEYS}
        info = {}
        for key in _PDF_METADATA_KEYS:
            value = tags.get(key)
            if value is None:
                for tag_key, tag_value in tags.items():
                    if str(tag_key).lower() == key.lower():
                        value = tag_value
                        break
            if value not in (None, ""):
                info[key] = str(value)
        extra = {}
        for key, value in custom.items():
            canonical = key_map.get(str(key).lower())
            if canonical is not None:
                if value not in (None, ""):
                    info[canonical] = str(value)
            else:
                extra[key] = value
        if extra:
            addition = " ".join(f"{key}:{value}" for key, value in extra.items())
            info["keywords"] = f"{info.get('keywords', '')} {addition}".strip()
        if not info:
            return False

        from core.utils import pdf_backend as pypdf

        tmp_path = f"{file_path}.meta.tmp"
        doc = pypdf.open(file_path)
        try:
            merged = {
                key: str((doc.metadata or {}).get(key) or "")
                for key in _PDF_METADATA_KEYS
            }
            merged.update(info)
            doc.set_metadata(merged)
            doc.save(tmp_path, garbage=3, deflate=True)
        finally:
            doc.close()
        try:
            os.replace(tmp_path, file_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return True

    if file_ext in ("docx", "pptx"):
        properties = {}
        for key, value in tags.items():
            name = str(key).lower()
            if name in _OOXML_METADATA_KEYS and value not in (None, ""):
                properties[name] = str(value)
        extra = {}
        for key, value in custom.items():
            name = str(key).lower()
            if name in _OOXML_METADATA_KEYS:
                if value not in (None, ""):
                    properties[name] = str(value)
            else:
                extra[key] = value
        if extra:
            addition = " ".join(f"{key}:{value}" for key, value in extra.items())
            properties["keywords"] = (
                f"{properties.get('keywords', '')} {addition}".strip()
            )
        if not properties:
            return False

        if file_ext == "docx":
            from docx import Document

            document = Document(file_path)
            for name, value in properties.items():
                setattr(document.core_properties, name, value)
            document.save(file_path)
        else:
            from pptx import Presentation

            presentation = Presentation(file_path)
            for name, value in properties.items():
                setattr(presentation.core_properties, name, value)
            presentation.save(file_path)
        return True

    return False


def _apply_movie_metadata(file_path: str, tags: dict, custom: dict) -> bool:
    values = {}
    for key, value in tags.items():
        name = str(key).strip()
        if not name or name.lower() in _MOVIE_TECHNICAL_TAGS:
            continue
        if isinstance(value, (dict, list, tuple)):
            continue
        values[name] = str(value)
    for key, value in custom.items():
        name = str(key).strip()
        if name:
            values[name] = str(value)
    if not values:
        return False

    file_ext = Path(file_path).suffix
    tmp_path = f"{file_path}.meta{file_ext}"
    cmd = [
        _ffmpeg_command(),
        "-y",
        "-i",
        file_path,
        "-map",
        "0",
        "-map_metadata",
        "0",
        "-c",
        "copy",
    ]
    for key, value in values.items():
        cmd.extend(["-metadata", f"{key}={value}"])
    cmd.append(tmp_path)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=300, check=False
        )
        if result.returncode != 0 or not os.path.isfile(tmp_path):
            return False
        os.replace(tmp_path, file_path)
        return True
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _apply_id3_tags(file_path: str, file_ext: str, common: dict, custom: dict) -> bool:
    return _write_audio_tags(file_path, file_ext, common, custom)


def _apply_vorbis_tags(
    file_path: str, file_ext: str, common: dict, custom: dict
) -> bool:
    return _write_audio_tags(file_path, file_ext, common, custom)


def _apply_mp4_tags(file_path: str, file_ext: str, common: dict, custom: dict) -> bool:
    return _write_audio_tags(file_path, file_ext, common, custom)


def _apply_asf_tags(file_path: str, file_ext: str, common: dict, custom: dict) -> bool:
    return _write_audio_tags(file_path, file_ext, common, custom)
