import os
import re
import time
import logging
import contextvars
import utils.language_support as lang

from pathlib import Path
from typing import ClassVar
from utils.category import Category
from core.utils.exit import end_with_msg
from utils.prog_logger import ProgLogger
from core.utils import pdf_backend as pypdf
from core.utils.metadata_handler import MetadataHandler
from core.utils.directory_watcher import DirectoryWatcher
from core.converter.audio_converter import AudioConverter
from core.converter.movie_converter import MovieConverter, _quality_ffmpeg_params
from core.converter.image_converter import ImageConverter
from core.converter.doc_converter import DocumentConverter
from core.utils.file_handler import FileHandler, effective_fps, natural_sort_key
from core.utils.time_ranges import (
    parse_split_points,
    parse_trim_range,
)
from core.utils.resolution import (
    available_resolutions,
    normalize_resolution,
    parse_resolution,
    resolution_allowed,
)
from moviepy import (
    AudioFileClip,
    VideoFileClip,
    ImageClip,
    concatenate_videoclips,
    concatenate_audioclips,
)


_SRT_TIMESTAMP_RE = re.compile(
    r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})"
    r"\s*-->\s*"
    r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def _srt_to_ms(hours: str, minutes: str, seconds: str, millis: str) -> int:
    # "00:00:01,500" -> 1500 (millis may carry 1-3 digits)
    return (int(hours) * 3600 + int(minutes) * 60 + int(seconds)) * 1000 + int(
        millis.ljust(3, "0")[:3]
    )


def _format_srt_timestamp(ms: int) -> str:
    ms = max(0, ms)
    hours, rem = divmod(ms, 3600000)
    minutes, rem = divmod(rem, 60000)
    seconds, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def _parse_srt_entries(content: str) -> list:
    # Split SRT content into [(start_ms, end_ms, [text lines])]
    entries = []
    for block in re.split(r"\r?\n\s*\r?\n", content.strip()):
        lines = block.strip().splitlines()
        if not lines:
            continue
        if "-->" in lines[0]:
            ts_line, text = lines[0], lines[1:]
        elif len(lines) >= 2 and "-->" in lines[1]:
            ts_line, text = lines[1], lines[2:]
        else:
            continue
        match = _SRT_TIMESTAMP_RE.search(ts_line)
        if not match:
            continue
        groups = match.groups()
        start = _srt_to_ms(*groups[:4])
        end = _srt_to_ms(*groups[4:])
        text = [line.rstrip() for line in text]
        while text and not text[-1].strip():
            text.pop()
        entries.append((start, end, text))
    return entries


_RUN_ERROR_COUNTER = contextvars.ContextVar(
    "any_to_any_run_error_counter", default=None
)


class _RunErrorCounter(logging.Handler):
    # Collect conversion errors so a finished run can report failure
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.records = []

    def emit(self, record):
        # Only count records emitted by this run, not a concurrent job's
        if _RUN_ERROR_COUNTER.get() is self:
            self.records.append(record)


class Controller:
    # Taking an input dir of files, converting them to specified or inferred target formats
    # Trigger via any_to_any.py script (see README.md)

    _STD_RES = (
        "3840x2160",
        "2560x1440",
        "1920x1080",
        "1280x720",
        "854x480",
        "640x360",
        "426x240",
    )
    _RES_ALIASES: ClassVar[dict] = {
        "4k": "3840x2160",
        "1440p": "2560x1440",
        "1080p": "1920x1080",
        "720p": "1280x720",
        "480p": "854x480",
        "360p": "640x360",
        "240p": "426x240",
    }
    _RES_ALL = frozenset(_STD_RES)  # <= 3840x2160
    _RES_HD = frozenset(_STD_RES[2:])  # <= 1920x1080
    _RES_SD = frozenset(_STD_RES[4:])  # <= 854x480
    _RES_HLS = frozenset({"426x240", "640x360", "854x480", "1280x720", "1920x1080"})

    def __init__(
        self,
        job_id=None,
        shared_progress_dict=None,
        locale=None,
        is_web: bool = False,
        progress_lock=None,
    ):
        self.prog_logger = ProgLogger(
            job_id=job_id,
            shared_progress_dict=shared_progress_dict,
            is_web=is_web,
            progress_lock=progress_lock,
        )

        self.locale = lang.get_system_language() if locale is None else locale

        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
        )
        self.event_logger = logging.getLogger(__name__)
        self.file_handler = FileHandler(self.event_logger, self.locale)
        self.metadata_handler = MetadataHandler(self.event_logger, self.locale)
        self.file_handler.metadata_callback = self._metadata_hook
        self.file_handler.file_completed_callback = self.prog_logger.file_completed

        self.audio_converter = AudioConverter(
            self.file_handler, self.prog_logger, self.event_logger, self.locale
        )
        self.movie_converter = MovieConverter(
            self.file_handler, self.prog_logger, self.event_logger, self.locale
        )
        self.doc_converter = DocumentConverter(
            self.file_handler, self.prog_logger, self.event_logger, self.locale
        )
        self.image_converter = ImageConverter(
            self.file_handler, self.prog_logger, self.event_logger, self.locale
        )

        # Dictionary of supported formats and respective information
        self._supported_formats = {
            Category.AUDIO: {
                "mp3": "libmp3lame",
                "flac": "flac",
                "aac": "aac",
                "ra": "aac",
                "ac3": "ac3",
                "apm": "adpcm_ima_apm",
                "ircam": "pcm_s16le",
                "dfpwm": "dfpwm",
                "dts": "dts",
                "ogg": "libvorbis",
                "wma": "wmav2",
                "wav": "pcm_s16le",
                "m4a": "aac",
                "aiff": "pcm_s16le",
                "weba": "libopus",
                "mka": "libvorbis",
                "wv": "wavpack",
                "tta": "tta",
                "m4b": "aac",
                "eac3": "eac3",
                "spx": "libvorbis",
                "mp2": "mp2",
                "caf": "pcm_s16be",
                "au": "pcm_s16be",
                "oga": "libvorbis",
                "opus": "libopus",
                "m3u8": "aac",
                "w64": "pcm_s16le",
                "mlp": "mlp",
                "adts": "aac",
                "sbc": "sbc",
                "thd": "truehd",
                "g722": "g722",
                "voc": "pcm_u8",
            },
            Category.IMAGE: {
                "gif": self.image_converter.to_gif,
                "png": self.image_converter.to_frames,
                "jpeg": self.image_converter.to_frames,
                "jpg": self.image_converter.to_frames,
                "bmp": self.image_converter.to_bmp,
                "webp": self.image_converter.to_webp,
                "tiff": self.image_converter.to_frames,
                "tga": self.image_converter.to_frames,
                "ps": self.image_converter.to_frames,
                "ico": self.image_converter.to_frames,
                "eps": self.image_converter.to_frames,
                "jpeg2000": self.image_converter.to_frames,
                "im": self.image_converter.to_frames,
                "pcx": self.image_converter.to_frames,
                "ppm": self.image_converter.to_frames,
                "heic": self.image_converter.to_heic,
                "heif": self.image_converter.to_heic,
                "avif": self.image_converter.to_heic,
            },
            Category.DOCUMENT: {
                "md": self.doc_converter.to_markdown,
                "pdf": self.doc_converter.to_pdf,
                "docx": self.doc_converter.to_office,
                "pptx": self.doc_converter.to_office,
                "srt": self.doc_converter.to_subtitles,
            },
            Category.MOVIE: {
                "webm": ["libvpx", self._RES_ALL],  # [lib, resolutions]
                "wtv": ["mpeg2video", self._RES_HD],
                "apng": ["apng", self._RES_ALL],
                "ivf": ["libaom-av1", self._RES_SD],
                "mov": ["libx264", self._RES_ALL],
                "mkv": ["libx264", self._RES_ALL],
                "avi": ["libx264", self._RES_ALL],
                "mp4": ["libx264", self._RES_ALL],
                "wmv": ["wmv2", self._RES_HD],
                "flv": ["libx264", self._RES_HD],
                "mjpeg": ["mjpeg", self._RES_HD],
                "m2ts": ["mpeg2video", self._RES_ALL],
                "3gp": ["libx264", self._RES_SD],
                "3g2": ["libx264", self._RES_SD],
                "asf": ["wmv2", self._RES_HD],
                "vob": ["mpeg2video", self._RES_SD],
                "ts": ["libx265", self._RES_ALL],
                "raw": ["rawvideo", self._RES_ALL],
                "mpg": ["mpeg2video", self._RES_HD],
                "mxf": ["mpeg2video", self._RES_ALL],
                "drc": ["libx265", self._RES_ALL],
                "swf": ["flv", self._RES_SD],
                "f4v": ["libx264", self._RES_ALL],
                "m4v": ["libx264", self._RES_ALL],
                "mts": ["mpeg2video", self._RES_ALL],
                "m2v": ["mpeg2video", self._RES_SD],
                "yuv": ["rawvideo", self._RES_ALL],
            },
            Category.MOVIE_CODECS: {
                "av1": [
                    "libaom-av1",
                    "mkv",
                    self._RES_ALL,
                ],  # [lib, fallback, resolutions]
                "avc": ["libx264", "mp4", self._RES_ALL],
                "vp9": ["libvpx-vp9", "mp4", self._RES_ALL],
                "vp8": ["libvpx", "webm", self._RES_ALL],
                "h265": ["libx265", "mkv", self._RES_ALL],
                "h264": ["libx264", "mkv", self._RES_ALL],
                "h263p": ["h263p", "mkv", self._RES_HD],
                "xvid": ["libxvid", "mp4", self._RES_ALL],
                "mpeg4": ["mpeg4", "mp4", self._RES_ALL],
                "theora": ["libtheora", "ogv", self._RES_ALL],
                "mpeg2": ["mpeg2video", "mp4", self._RES_ALL],
                "mpeg1": ["mpeg1video", "mp4", self._RES_SD],
                "hevc": ["libx265", "mkv", self._RES_ALL],
                "prores": ["prores", "mkv", self._RES_ALL],
                "huffyuv": ["huffyuv", "mkv", self._RES_ALL],
                "ffv1": ["ffv1", "mkv", self._RES_ALL],
                "ffvhuff": ["ffvhuff", "mkv", self._RES_ALL],
                "v210": ["v210", "mkv", self._RES_ALL],
                "v410": ["v410", "mkv", self._RES_ALL],
                "v308": ["v308", "mkv", self._RES_ALL],
                "v408": ["v408", "mkv", self._RES_ALL],
                "zlib": ["zlib", "mkv", self._RES_ALL],
                "qtrle": ["qtrle", "mkv", self._RES_ALL],
                "snow": ["snow", "mkv", self._RES_ALL],
                "svq1": ["svq1", "mkv", self._RES_ALL],
                "utvideo": ["utvideo", "mkv", self._RES_ALL],
                "cinepak": ["cinepak", "mkv", self._RES_ALL],
                "msmpeg4": ["msmpeg4", "mkv", self._RES_ALL],
                "h264_nvenc": ["h264_nvenc", "mp4", self._RES_ALL],
                "vpx": ["libvpx", "webm", self._RES_ALL],
                "h264_rgb": ["libx264rgb", "mkv", self._RES_ALL],
                "mpeg2video": ["mpeg2video", "mpg", self._RES_ALL],
                "prores_ks": ["prores_ks", "mkv", self._RES_ALL],
                "vc2": ["vc2", "mkv", self._RES_ALL],
                "flv1": ["flv", "flv", self._RES_HD],
            },
            Category.PROTOCOLS: {
                "hls": [
                    "hls",
                    "mkv",
                    self._RES_HLS,
                ],  # [protocol, fallback, resolutions]
                "dash": ["dash", "mkv", self._RES_HLS],
            },
        }

        # Keysets for speedy format lookups
        self._fmt_audio_keys = set(self._supported_formats[Category.AUDIO].keys())
        self._fmt_image_keys = set(self._supported_formats[Category.IMAGE].keys())
        self._fmt_doc_keys = set(self._supported_formats[Category.DOCUMENT].keys())
        self._fmt_movie_keys = set(self._supported_formats[Category.MOVIE].keys())
        self._fmt_codec_keys = set(
            self._supported_formats[Category.MOVIE_CODECS].keys()
        )
        self._fmt_protocol_keys = set(
            self._supported_formats[Category.PROTOCOLS].keys()
        )
        self._format_category = {
            fmt: category.value
            for category, formats in self._supported_formats.items()
            for fmt in formats
        }

        # Used in CLI information output
        self.supported_formats = [
            format
            for formats in self._supported_formats.values()
            for format in formats.keys()
        ]
        self.web_host = None  # Web interface host address
        self.high, self.medium, self.low = (
            "high",
            "medium",
            "low",
        )  # Quality step indicators
        self.quality = None

        # Metadata handling flags
        self.preserve_meta = False
        self.custom_tags = {}
        self.strip_meta = False
        self.burn_subs = False
        self.trim_range = None
        self.split_points = None

    def format_capabilities(self) -> list:
        from core.utils.format_capabilities import collect_format_capabilities

        return collect_format_capabilities(self._supported_formats)

    def format_capabilities_report(self) -> str:
        from core.utils.format_capabilities import render_format_capabilities

        return render_format_capabilities(self.format_capabilities())

    def _audio_bitrate(self, format: str, quality: str) -> str:
        # Return bitrate for audio conversion
        # If formats allow for a higher bitrate, we shift our scale accordingly
        if format in [
            "flac",
            "wav",
            "aac",
            "aiff",
            "eac3",
            "dts",
            "au",
            "wv",
            "tta",
            "mlp",
        ]:
            return {
                self.high: "500k",
                self.medium: "320k",
                self.low: "192k",
            }.get(quality, None)
        else:
            return {
                self.high: "320k",
                self.medium: "192k",
                self.low: "128k",
            }.get(quality, None)

    def run(self, *args, **kwargs) -> None:
        self.file_handler.reset_run_outputs()
        error_counter = _RunErrorCounter()
        run_logger = logging.getLogger("core")
        run_logger.addHandler(error_counter)
        run_token = _RUN_ERROR_COUNTER.set(error_counter)
        try:
            result = self._run_impl(*args, **kwargs)
            if error_counter.records and not self.file_handler.has_run_outputs():
                end_with_msg(
                    self.event_logger,
                    SystemExit,
                    f"[!] {lang.get_translation('error', self.locale)}: "
                    f"{len(error_counter.records)} conversion(s) failed - "
                    f"{error_counter.records[-1].getMessage()}",
                )
            return result
        finally:
            _RUN_ERROR_COUNTER.reset(run_token)
            run_logger.removeHandler(error_counter)
            self.file_handler.release_job_claims()

    def _run_impl(
        self,
        input_path_args: list,
        format: str | list,
        output: str,
        framerate: int,
        quality: str,
        split: str,
        merge: bool,
        concat: bool,
        delete: bool,
        across: bool,
        recursive: bool,
        dropzone: bool,
        language: str,
        workers: int,
        preserve_meta: bool = False,
        add_tag: list = None,
        strip_meta: bool = False,
        resolution: str = None,
        burn_subs: bool = False,
        trim: str = None,
        split_at: str = None,
    ) -> None:
        # Convert media files to defined formats or
        # merge or concatenate, according to the arguments
        if workers is not None:
            try:
                # worker value must be >= 1, fallback to 1 if not
                self.file_handler.max_workers = max(1, int(workers or 1))
            except (TypeError, ValueError):
                pass

        # Derive list structure from comma-separated formats in string, proceed with list only
        if isinstance(format, str):
            formats = (
                [fmt.strip() for fmt in format.split(",") if fmt.strip()]
                if format
                else []
            )
        elif isinstance(format, list):
            formats = format
        else:
            formats = []

        input_path_args = (
            input_path_args if input_path_args is not None else [os.getcwd()]
        )

        input_paths = []
        starts_new_path = False

        for arg in input_path_args:
            # "-N" token starts a new input path
            marker = re.match(r"^-\d+(?:\s+(.+))?$", arg)
            if marker and not os.path.exists(arg):
                trailing = marker.group(1)
                if trailing:
                    input_paths.append(trailing.strip())
                    starts_new_path = False
                else:
                    starts_new_path = True
                continue

            if starts_new_path or not input_paths:
                input_paths.append(arg)
                starts_new_path = False
                continue

            previous = input_paths[-1]
            joined = f"{previous} {arg}".strip()

            if os.path.isabs(arg):
                input_paths.append(arg)
            elif os.path.exists(joined) and not os.path.exists(previous):
                input_paths[-1] = joined
            elif os.path.exists(arg):
                input_paths.append(arg)
            elif not os.path.exists(previous):
                input_paths[-1] = joined
            else:
                input_paths.append(arg)

        self.across = across
        self.recursive = recursive
        self.merging = merge
        self.concatenating = concat
        concat_across_inputs = concat and all(
            os.path.isfile(path) for path in input_paths
        )
        self.page_ranges = split
        self.framerate = framerate
        self.delete = delete
        self.quality = (
            (
                quality.lower()
                if quality and quality.lower() in [self.high, self.medium, self.low]
                else None
            )
            if quality is not None
            else None
        )

        self.preserve_meta = preserve_meta
        self.strip_meta = strip_meta
        self.burn_subs = burn_subs
        self.metadata_handler.metadata_dir = None
        if trim is not None and split_at is not None:
            end_with_msg(
                self.event_logger,
                ValueError,
                f"[!] {lang.get_translation('error', self.locale)}: "
                "--trim and --split-at are mutually exclusive.",
            )
        if (trim is not None or split_at is not None) and (
            self.merging or self.concatenating or self.page_ranges is not None
        ):
            end_with_msg(
                self.event_logger,
                ValueError,
                f"[!] {lang.get_translation('error', self.locale)}: "
                "time trimming/splitting cannot be combined with "
                "--merge, --concat or --split.",
            )
        self.trim_range = None
        if trim is not None:
            self.trim_range = parse_trim_range(trim)
            if self.trim_range is None:
                end_with_msg(
                    self.event_logger,
                    ValueError,
                    f"[!] {lang.get_translation('error', self.locale)}: "
                    f"invalid --trim range '{trim}' (expected START-END, "
                    "e.g. 00:00:30-00:01:45).",
                )
        self.split_points = None
        if split_at is not None:
            self.split_points = parse_split_points(split_at)
            if self.split_points is None:
                end_with_msg(
                    self.event_logger,
                    ValueError,
                    f"[!] {lang.get_translation('error', self.locale)}: "
                    f"invalid --split-at points '{split_at}' (expected "
                    "comma-separated times, e.g. 60,120).",
                )
        self.custom_tags = self.metadata_handler.parse_custom_tags(add_tag or [])
        # Normalize --resolution to its canonical 'WxH' form upfront so every
        # downstream consumer (dropzone included) receives a validated value.
        if resolution is not None:
            requested = normalize_resolution(
                self._RES_ALIASES, self._RES_ALL, resolution
            )
            if requested is None:
                end_with_msg(
                    self.event_logger,
                    ValueError,
                    f"[!] {lang.get_translation('error', self.locale)}: "
                    f"Unknown resolution '{resolution}'. Available resolutions: "
                    f"{', '.join(self._STD_RES)}.",
                )
            self.resolution = requested
        else:
            self.resolution = None

        if language is not None:
            if re.match(r"^[a-z]{2}_[A-Z]{2}$", language) and language in (
                lang.LANGUAGE_CODES
            ):
                self.locale = lang.LANGUAGE_CODES[language]
                self.file_handler.locale = self.locale
                self.metadata_handler.locale = self.locale
                self.audio_converter.locale = self.locale
                self.movie_converter.locale = self.locale
                self.image_converter.locale = self.locale
                self.doc_converter.locale = self.locale
            else:
                self.event_logger.warning(
                    f"[!] {lang.get_translation('lang_not_supported', self.locale)}"
                )

        # Output path
        if len(input_paths) == 1:
            self.output = output if output is not None else input_paths[0]
        else:
            self.output = output

        # Handle single file output path (could be a file path like /path/to/output.jpg)
        if self.output is not None:
            if os.path.isdir(self.output):
                pass
            elif os.path.isfile(self.output):
                self.output = os.path.dirname(self.output) or "."
            elif "." in os.path.basename(self.output):
                self.output = os.path.dirname(self.output) or "."

        # Validate input paths exist before any directory creation
        for input_path in input_paths:
            if not os.path.exists(input_path):
                end_with_msg(
                    self.event_logger,
                    FileNotFoundError,
                    f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('no_dir_exist', self.locale).replace('[dir]', f'{os.path.abspath(input_path)}')}",
                )

        if self.output is not None and not os.path.exists(self.output):
            os.makedirs(self.output)

        file_paths = {}
        found_files, saw_movies = False, False

        if formats and self.resolution is not None:
            self._validate_resolution(file_paths, formats)
        for input_path in input_paths:
            input_path = os.path.abspath(input_path)
            try:
                file_paths = self.file_handler.get_file_paths(
                    input_path, file_paths, self._supported_formats
                )
            except FileNotFoundError:
                end_with_msg(
                    self.event_logger,
                    FileNotFoundError,
                    f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('no_dir_exist', self.locale).replace('[dir]', f'{input_path}')}",
                )
            self.input = Path(input_path)
            self.output = (
                Path(os.path.abspath(self.output))
                if self.output is not None
                else None
            )

            if self.output is None:
                end_with_msg(
                    self.event_logger,
                    ValueError,
                    f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('no_out_multi_in', self.locale)}",
                )

            # Dropzone
            if dropzone:
                if self.input == self.output or self.input in self.output.parents:
                    end_with_msg(
                        self.event_logger,
                        None,
                        f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('dropzone_diff', self.locale)}",
                    )
                self.target_format = formats[0].lower() if formats else None
                self.target_formats = [fmt.lower() for fmt in formats]
                if self.preserve_meta or self.custom_tags:
                    self.metadata_handler.set_metadata_dir(str(self.output))
                self.event_logger.info(
                    f"[>] {lang.get_translation('dropzone_active', self.locale)} {self.input}"
                )
                self.watch_dropzone(self.input)
                return

            # Recursion
            if self.recursive:
                has_subdirs = False
                if os.path.isdir(self.input):
                    with os.scandir(self.input) as it:
                        has_subdirs = any(entry.is_dir() for entry in it)
                if has_subdirs:
                    if across or concat_across_inputs:
                        prefix = input_path + os.sep
                        for category in list(file_paths):
                            file_paths[category] = [
                                entry
                                for entry in file_paths[category]
                                if entry[0] != prefix
                            ]
                    else:
                        file_paths = {}
                    for root, dirs, _ in os.walk(self.input):
                        dirs[:] = sorted(
                            (d for d in dirs if not d.endswith(("_hls", "_dash"))),
                            key=natural_sort_key,
                        )
                        try:
                            file_paths = self.file_handler.get_file_paths(
                                root, file_paths, self._supported_formats
                            )
                        except FileNotFoundError:
                            end_with_msg(
                                self.event_logger,
                                FileNotFoundError,
                                f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('no_dir_exist', self.locale).replace('[dir]', f'{root}')}",
                            )

            if not any(file_paths.values()):
                input_path_str = f"'{input_path}'"
                if len(input_paths) > 1:
                    self.event_logger.info(
                        f"[!] {lang.get_translation('no_media_found', self.locale).replace('[path]', input_path_str)} - {lang.get_translation('skipping', self.locale)}"
                    )
                else:
                    end_with_msg(
                        self.event_logger,
                        None,
                        f"[!] {lang.get_translation('no_media_found', self.locale).replace('[path]', input_path_str)}",
                    )
                continue

            saw_movies = saw_movies or bool(file_paths[Category.MOVIE])

            if not across and not concat_across_inputs:
                if (
                    not formats
                    and self.resolution is not None
                    and file_paths[Category.MOVIE]
                ):
                    self._validate_resolution(file_paths, formats)
                dispatch_groups = [(self.output, file_paths)]
                if (
                    self.recursive
                    and self.input == self.output
                    and not self.merging
                    and not self.concatenating
                ):
                    grouped = {}
                    for category, entries in file_paths.items():
                        for entry in entries:
                            grouped.setdefault(entry[0], {}).setdefault(
                                category, []
                            ).append(entry)
                    if grouped:
                        for group in grouped.values():
                            for category in file_paths:
                                group.setdefault(category, [])
                        dispatch_groups = [
                            (Path(directory), grouped[directory])
                            for directory in sorted(grouped)
                        ]
                root_output = self.output
                try:
                    for group_output, group in dispatch_groups:
                        self.output = group_output
                        if self.preserve_meta or self.custom_tags:
                            self.metadata_handler.set_metadata_dir(str(self.output))
                        self._dispatch_targets(group, formats)
                        found_files = found_files or bool(group)
                finally:
                    self.output = root_output
                file_paths = {}

        if across or concat_across_inputs:
            if self.preserve_meta or self.custom_tags:
                self.metadata_handler.set_metadata_dir(str(self.output))
            if (
                not formats
                and self.resolution is not None
                and file_paths[Category.MOVIE]
            ):
                self._validate_resolution(file_paths, formats)
            self._dispatch_targets(file_paths, formats)
            found_files = found_files or any(file_paths.values())

        if not formats and self.resolution is not None and not saw_movies:
            self._validate_resolution(
                {category: [] for category in self._supported_formats}, formats
            )

        if not found_files:
            self.event_logger.warning(
                f"{lang.get_translation('no_media_general', self.locale)}"
            )

        self.event_logger.info(
            f"[+] {lang.get_translation('job_finished', self.locale)}"
        )

    def _dispatch_targets(self, file_paths: dict, formats: list) -> None:
        # Dispatch one conversion foeach requested format, then merge/concat and
        # split-only jobs when no format was given
        if self.page_ranges is not None:
            self.target_format = None
            self.split(file_paths, self.page_ranges)
            return
        if self.merging:
            formats = formats[:1]
        requested_delete = self.delete
        track_outputs = requested_delete and len(formats) > 1
        successful = None
        try:
            for fmt in formats:
                self.delete = requested_delete and not track_outputs
                self.target_format = fmt.lower() if fmt else None
                if track_outputs:
                    self.file_handler._tracked_outputs = {}
                self.process_file_paths(file_paths)
                if track_outputs:
                    outputs = self.file_handler._tracked_outputs
                    if successful is None:
                        successful = {
                            source: [paths] for source, paths in outputs.items()
                        }
                    else:
                        successful = {
                            source: previous + [outputs[source]]
                            for source, previous in successful.items()
                            if source in outputs
                        }
            if track_outputs:
                for source, output_groups in (successful or {}).items():
                    if all(
                        any(os.path.isfile(path) for path in group)
                        for group in output_groups
                    ):
                        self.file_handler.remove_source(source)
        finally:
            self.file_handler._tracked_outputs = None
            self.delete = requested_delete
        if not formats and (
            self.merging
            or self.concatenating
            or self.resolution is not None
            or self.burn_subs
            or self._time_edit_requested()
        ):
            self.target_format = None
            self.process_file_paths(file_paths)

    def _validate_resolution(self, file_paths: dict, formats: list = None) -> None:
        # Ensure the requested resolution is valid for every effective target
        # format. On a mismatch, list the available resolutions and exit so the
        # user can retry with a supported value.
        formats = formats or []
        requested = normalize_resolution(
            self._RES_ALIASES, self._RES_ALL, self.resolution
        )
        if requested is None:
            end_with_msg(
                self.event_logger,
                ValueError,
                f"[!] {lang.get_translation('error', self.locale)}: "
                f"Unknown resolution '{self.resolution}'. Available resolutions: "
                f"{', '.join(self._STD_RES)}.",
            )

        if formats:
            targets = [fmt.lower() for fmt in formats]
        else:
            targets = [movie_set[2] for movie_set in file_paths[Category.MOVIE]]

        if not targets:
            detail = ", ".join(formats) if formats else "no movie files found"
            end_with_msg(
                self.event_logger,
                ValueError,
                f"[!] {lang.get_translation('error', self.locale)}: "
                f"Resolution '{self.resolution}' cannot be applied - resizing is "
                f"only supported for movie formats, codecs and protocols "
                f"({detail}).",
            )

        for fmt in targets:
            if fmt in self._fmt_movie_keys:
                category = self._supported_formats[Category.MOVIE]
            elif fmt in self._fmt_codec_keys:
                category = self._supported_formats[Category.MOVIE_CODECS]
            elif fmt in self._fmt_protocol_keys:
                category = self._supported_formats[Category.PROTOCOLS]
            else:
                end_with_msg(
                    self.event_logger,
                    ValueError,
                    f"[!] {lang.get_translation('error', self.locale)}: "
                    f"Resolution '{requested}' cannot be applied - resizing is "
                    f"only supported for movie formats, codecs and protocols "
                    f"('{fmt}').",
                )
            if not resolution_allowed(category, fmt, requested):
                available = available_resolutions(category, fmt)
                end_with_msg(
                    self.event_logger,
                    ValueError,
                    f"[!] {lang.get_translation('error', self.locale)}: "
                    f"Resolution '{requested}' is not supported for format "
                    f"'{fmt}'. Available resolutions for '{fmt}': "
                    f"{', '.join(available)}.",
                )

        # Canonical form used from here on
        self.resolution = requested

    def _resize_movies(self, file_paths: dict) -> None:
        # Resize each movie file to the requested resolution while keeping its
        # original file format (used when no -f/--format target is given).
        for movie_path_set in file_paths[Category.MOVIE]:
            fmt = movie_path_set[2]
            if fmt not in self._fmt_movie_keys:
                continue
            self.movie_converter.to_movie(
                input=self.input,
                output=self.output,
                recursive=self.recursive,
                file_paths={
                    Category.IMAGE: [],
                    Category.MOVIE: [movie_path_set],
                    Category.DOCUMENT: [],
                },
                format=fmt,
                framerate=self.framerate,
                codec=self._supported_formats[Category.MOVIE][fmt][0],
                delete=self.delete,
                resolution=self.resolution,
                burn_subs=self.burn_subs,
                quality=self.quality,
            )

    def _time_edit_requested(self) -> bool:
        return self.trim_range is not None or self.split_points is not None

    def _edit_media(self, file_paths: dict) -> None:
        if not self._time_edit_requested():
            self._resize_movies(file_paths)
            return

        audio_by_format = {}
        for audio_path_set in file_paths.get(Category.AUDIO, []):
            fmt = audio_path_set[2]
            if fmt not in self._fmt_audio_keys:
                self.event_logger.warning(
                    f"[!] time edit: unsupported audio format '{fmt}' for "
                    f'"{audio_path_set[1]}.{fmt}" - '
                    f"{lang.get_translation('skipping', self.locale)}"
                )
                continue
            audio_by_format.setdefault(fmt, []).append(audio_path_set)
        for fmt, audio_sets in audio_by_format.items():
            self.audio_converter.to_audio(
                file_paths={Category.AUDIO: audio_sets, Category.MOVIE: []},
                format=fmt,
                codec=self._supported_formats[Category.AUDIO][fmt],
                recursive=self.recursive,
                bitrate=self._audio_bitrate(fmt, self.quality),
                input=self.input,
                output=self.output,
                delete=self.delete,
                trim=self.trim_range,
                split_at=self.split_points,
            )

        movie_by_format = {}
        for movie_path_set in file_paths.get(Category.MOVIE, []):
            fmt = movie_path_set[2]
            if fmt not in self._fmt_movie_keys:
                self.event_logger.warning(
                    f"[!] time edit: unsupported movie format '{fmt}' for "
                    f'"{movie_path_set[1]}.{fmt}" - '
                    f"{lang.get_translation('skipping', self.locale)}"
                )
                continue
            movie_by_format.setdefault(fmt, []).append(movie_path_set)
        for fmt, movie_sets in movie_by_format.items():
            self.movie_converter.to_movie(
                input=self.input,
                output=self.output,
                recursive=self.recursive,
                file_paths={
                    Category.IMAGE: [],
                    Category.MOVIE: movie_sets,
                    Category.DOCUMENT: [],
                },
                format=fmt,
                framerate=self.framerate,
                codec=self._supported_formats[Category.MOVIE][fmt][0],
                delete=self.delete,
                resolution=self.resolution,
                burn_subs=self.burn_subs,
                trim=self.trim_range,
                split_at=self.split_points,
                quality=self.quality,
            )

    def process_file_paths(self, file_paths: dict) -> None:
        # Check if value associated to format is tuple/string or function to call specific conversion
        self.file_handler.check_cancelled()
        if self.merging:
            self.merge(file_paths, getattr(self, "across", False))
        elif self.concatenating:
            self.concat(file_paths, getattr(self, "target_format", None))
        elif self.target_format is None and (
            self.resolution is not None or self.burn_subs or self._time_edit_requested()
        ):
            self._edit_media(file_paths)
        elif self.target_format in self._fmt_movie_keys:
            self.movie_converter.to_movie(
                input=self.input,
                output=self.output,
                recursive=self.recursive,
                file_paths=file_paths,
                format=self.target_format,
                framerate=self.framerate,
                codec=self._supported_formats[Category.MOVIE][self.target_format][0],
                delete=self.delete,
                resolution=self.resolution,
                burn_subs=self.burn_subs,
                trim=self.trim_range,
                split_at=self.split_points,
                quality=self.quality,
            )
        elif self.target_format in self._fmt_audio_keys:
            self.audio_converter.to_audio(
                file_paths=file_paths,
                format=self.target_format,
                codec=self._supported_formats[Category.AUDIO][self.target_format],
                recursive=self.recursive,
                bitrate=self._audio_bitrate(self.target_format, self.quality),
                input=self.input,
                output=self.output,
                delete=self.delete,
                trim=self.trim_range,
                split_at=self.split_points,
            )
        elif self.target_format in self._fmt_codec_keys:
            self.movie_converter.to_codec(
                input=self.input,
                output=self.output,
                format=self.target_format,
                recursive=self.recursive,
                file_paths=file_paths,
                framerate=self.framerate,
                codec=self._supported_formats[Category.MOVIE_CODECS][
                    self.target_format
                ][:2],
                delete=self.delete,
                resolution=self.resolution,
                burn_subs=self.burn_subs,
                trim=self.trim_range,
                split_at=self.split_points,
                quality=self.quality,
            )
        elif self.target_format in self._fmt_image_keys:
            self._supported_formats[Category.IMAGE][self.target_format](
                self.input,
                self.output,
                file_paths,
                self._supported_formats,
                self.framerate,
                self.target_format,
                self.delete,
                quality=self.quality,
            )
        elif self.target_format in self._fmt_doc_keys:
            self._supported_formats[Category.DOCUMENT][self.target_format](
                self.output, file_paths, self.target_format, self.delete
            )
        elif self.target_format in self._fmt_protocol_keys:
            self.movie_converter.to_protocol(
                output=self.output,
                input=self.input,
                file_paths=file_paths,
                supported_formats=self._supported_formats,
                protocol=self._supported_formats[Category.PROTOCOLS][
                    self.target_format
                ],
                delete=self.delete,
                resolution=self.resolution,
            )
        elif self.page_ranges is not None:
            self.split(file_paths, self.page_ranges)
        else:
            # Handle unsupported formats here
            end_with_msg(
                self.event_logger,
                ValueError,
                f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('output_list', self.locale).replace('[list]', str(list(self.supported_formats)))}",
            )

    def watch_dropzone(self, watch_path: str) -> None:
        # Watch a directory for new files, process them automatically
        def _wait_until_settled(file_path: str, stable_window: float = 1.0) -> bool:
            # Convert once file size has stopped changing
            deadline = time.time() + 60.0
            last_size = None
            stable_since = None
            while time.time() < deadline:
                try:
                    size = os.path.getsize(file_path)
                except OSError:
                    return False
                if size != last_size:
                    last_size, stable_since = size, time.time()
                elif (
                    stable_since is not None
                    and time.time() - stable_since >= stable_window
                ):
                    return True
                time.sleep(0.25)
            return False

        def handle_file_event(event_type: str, file_path: str) -> None:
            if event_type == "created":
                try:
                    self.event_logger.info(
                        f"[>] {lang.get_translation('dropzone_new_file', self.locale)}: {file_path}"
                    )
                    if os.path.isfile(file_path):
                        if not _wait_until_settled(file_path):
                            self.event_logger.info(
                                f"[!] {lang.get_translation('skipping', self.locale)}: {file_path}"
                            )
                            return
                        dropzone_controller.input = file_path

                        file_paths = dropzone_controller.file_handler.get_file_paths(
                            file_path,
                            supported_formats=dropzone_controller._supported_formats,
                        )
                        if any(file_paths.values()):
                            try:
                                if (
                                    dropzone_controller.resolution is not None
                                    and dropzone_controller.target_format is None
                                    and file_paths.get(Category.MOVIE)
                                ):
                                    dropzone_controller._validate_resolution(
                                        file_paths, []
                                    )
                                dropzone_controller._dispatch_targets(
                                    file_paths, self.target_formats
                                )
                            except Exception as e:
                                self.event_logger.error(
                                    f"{lang.get_translation('error', self.locale)}: {file_path} - {str(e)}"
                                )
                            finally:
                                self.file_handler.release_job_claims()
                                self.file_handler.reset_run_outputs()
                except Exception as e:
                    self.event_logger.error(
                        f"{lang.get_translation('error', self.locale)}: {file_path} - {str(e)}"
                    )

        try:
            watch_path = os.path.abspath(watch_path)
            if not os.path.exists(watch_path):
                self.event_logger.error(
                    f"{lang.get_translation('not_exist_not_dir', self.locale)}: {watch_path}"
                )
                return
            if not os.path.isdir(watch_path):
                self.event_logger.error(
                    f"{lang.get_translation('watch_not_dir', self.locale)}: {watch_path}"
                )
                return

            self.event_logger.info(
                f"[>] {lang.get_translation('watch_start', self.locale)}: {watch_path}"
            )
            self.event_logger.info(
                f"[>] {lang.get_translation('watch_stop', self.locale)}"
            )

            # Per-event controller with distinct settings
            dropzone_controller = self.__class__()
            dropzone_controller.output = self.output
            dropzone_controller.delete = True  # Delete original files after processing
            dropzone_controller.locale = self.locale
            dropzone_controller.framerate = self.framerate
            dropzone_controller.quality = self.quality
            dropzone_controller.merging = self.merging
            dropzone_controller.concatenating = self.concatenating
            dropzone_controller.recursive = True
            dropzone_controller.resolution = self.resolution
            dropzone_controller.event_logger = self.event_logger
            dropzone_controller.file_handler = self.file_handler
            dropzone_controller.target_format = self.target_format
            dropzone_controller.page_ranges = self.page_ranges
            dropzone_controller.preserve_meta = self.preserve_meta
            dropzone_controller.custom_tags = self.custom_tags
            dropzone_controller.strip_meta = self.strip_meta
            dropzone_controller.burn_subs = self.burn_subs
            dropzone_controller.trim_range = self.trim_range
            dropzone_controller.split_points = self.split_points
            dropzone_controller.metadata_handler = self.metadata_handler
            dropzone_controller.prog_logger = self.prog_logger
            for converter in (
                dropzone_controller.audio_converter,
                dropzone_controller.movie_converter,
                dropzone_controller.image_converter,
                dropzone_controller.doc_converter,
            ):
                converter.file_handler = self.file_handler
                converter.prog_logger = self.prog_logger
                converter.event_logger = self.event_logger
                converter.locale = self.locale

            with DirectoryWatcher(watch_path, handle_file_event) as watcher:
                watcher.watch()

        except KeyboardInterrupt:
            self.event_logger.info(
                f"\n[!] {lang.get_translation('watch_halt', self.locale)}"
            )
        except Exception as e:
            self.event_logger.error(
                f"{lang.get_translation('error', self.locale)}: {str(e)}"
            )
            raise

    def _category_for_format(self, source_format: str) -> str | None:
        # Map file format ('mp3', 'png') back to category
        # Returns e.g. 'audio' or 'image'
        return self._format_category.get(source_format)

    def _metadata_hook(
        self, input_file_path: str, output_file_path: str, source_format: str
    ) -> None:
        # Invoked by FileHandler.post_process after every successful conversion.
        if not (self.preserve_meta or self.custom_tags or self.strip_meta):
            return
        file_type = self._category_for_format(source_format)
        if file_type is None:
            return
        self._handle_metadata(input_file_path, output_file_path, file_type)

    def _handle_metadata(
        self, input_file_path: str, output_file_path: str, file_type: str
    ) -> None:
        # Handle metadata extraction and preservation for converted files.
        # Extracts metadata from input file and optionally applies to output file.
        if not self.preserve_meta and not self.custom_tags and not self.strip_meta:
            return

        try:
            # Extract metadata from original file
            if self.preserve_meta or self.custom_tags:
                metadata = self.metadata_handler.extract_metadata(
                    input_file_path, file_type
                )
                if self.custom_tags:
                    metadata = self.metadata_handler.add_custom_tags(
                        metadata, self.custom_tags
                    )
                self.metadata_handler.save_metadata(
                    input_file_path, metadata, output_file_path
                )

                # Try to apply tags back to output file (if supported)
                self.metadata_handler.apply_metadata_to_file(output_file_path, metadata)

            if self.strip_meta:
                out_ext = os.path.splitext(output_file_path)[1].lower().lstrip(".")
                out_type = self._category_for_format(out_ext) or file_type
                self.metadata_handler.strip_metadata(output_file_path, out_type)

        except Exception as e:
            self.event_logger.debug(
                f"Metadata handling skipped for {output_file_path}: {e}"
            )

    def split(self, file_paths: dict, page_ranges) -> None:
        for doc_path_set in file_paths[Category.DOCUMENT]:
            self.prog_logger.update_shared(f"splitting {doc_path_set[1]}")
            if doc_path_set[2] == "pdf":
                self.doc_converter.split_pdf(
                    output=self.output,
                    doc_path_set=doc_path_set,
                    format="pdf",
                    delete=self.delete,
                    page_ranges=page_ranges,
                )
            else:
                self.event_logger.warning(
                    f"[!] split: only PDF splitting is supported, skipping "
                    f'"{doc_path_set[1]}.{doc_path_set[2]}" - '
                    f"{lang.get_translation('skipping', self.locale)}"
                )

    def concat(self, file_paths: dict, format: str = None) -> None:
        # Concat files of same type (img/movie/audio) back to back
        # -d may only remove participating files, not everything in path
        audio_out_path, video_out_path = None, None
        srt_out_path, gif_out_path, pdf_out_path = None, None, None
        concat_audios, concat_movies, concat_images = [], [], []
        concat_pdfs, concat_srts = [], []

        def _concat_out_path(file_name):
            output_path = os.path.abspath(os.path.join(self.output, file_name))
            return self.file_handler._resolve_output_file_conflict(output_path)

        if file_paths[Category.AUDIO] and (
            format is None or format in self._supported_formats[Category.AUDIO]
        ):
            audio_clips = []
            concat_audio = None
            try:
                for audio_path_set in file_paths[Category.AUDIO]:
                    audio_clips.append(
                        AudioFileClip(self.file_handler.join_back(audio_path_set))
                    )
                concat_audio = concatenate_audioclips(audio_clips)
                audio_format = format if format is not None else "mp3"
                audio_out_path = _concat_out_path(
                    f"concatenated_audio.{audio_format}"
                )
                concat_audio.write_audiofile(
                    audio_out_path,
                    codec=self._supported_formats[Category.AUDIO][audio_format],
                    bitrate=self._audio_bitrate(audio_format, self.quality)
                    if self.quality is not None
                    else getattr(concat_audio, "bitrate", "192k"),
                    logger=self.prog_logger,
                )
            finally:
                if concat_audio is not None:
                    concat_audio.close()
                for clip in audio_clips:
                    try:
                        clip.close()
                    except Exception:
                        pass
            concat_audios = list(file_paths[Category.AUDIO])

        if file_paths[Category.MOVIE] and (
            format is None or format in self._supported_formats[Category.MOVIE]
        ):
            video_clips = []
            concat_vid = None
            try:
                for movie_path_set in file_paths[Category.MOVIE]:
                    video_clips.append(
                        VideoFileClip(
                            self.file_handler.join_back(movie_path_set),
                            audio=True,
                            fps_source="tbr",
                        )
                    )
                concat_vid = concatenate_videoclips(video_clips, method="compose")
                video_format = format if format is not None else "mp4"
                video_out_path = _concat_out_path(
                    f"concatenated_video.{video_format}"
                )
                concat_vid.write_videofile(
                    video_out_path,
                    fps=effective_fps(concat_vid.fps, self.framerate),
                    codec=self._supported_formats[Category.MOVIE][video_format][0],
                    logger=self.prog_logger,
                )
            finally:
                if concat_vid is not None:
                    concat_vid.close()
                for clip in video_clips:
                    try:
                        clip.close()
                    except Exception:
                        pass
            concat_movies = list(file_paths[Category.MOVIE])

        if file_paths[Category.IMAGE] and (format is None or format == "gif"):
            gif_out_path = _concat_out_path("concatenated_image.gif")
            gif_fps = self.framerate if self.framerate is not None else 12
            image_clips = []
            concatenated_image = None
            try:
                for image_path_set in file_paths[Category.IMAGE]:
                    image_clips.append(
                        ImageClip(
                            self.file_handler.join_back(image_path_set)
                        ).with_duration(1 / gif_fps)
                    )
                concatenated_image = concatenate_videoclips(
                    image_clips, method="compose"
                )
                concatenated_image.write_gif(
                    gif_out_path, fps=gif_fps, logger=self.prog_logger
                )
            finally:
                if concatenated_image is not None:
                    concatenated_image.close()
                for clip in image_clips:
                    try:
                        clip.close()
                    except Exception:
                        pass
            concat_images = list(file_paths[Category.IMAGE])

        if file_paths[Category.DOCUMENT] and (
            format is None or format in self._supported_formats[Category.DOCUMENT]
        ):
            want_pdf = format in (None, "pdf")
            want_srt = format in (None, "srt")
            pdfs = sorted(
                (
                    doc_path_set
                    for doc_path_set in file_paths[Category.DOCUMENT]
                    if doc_path_set[2] == "pdf" and want_pdf
                ),
                key=lambda x: x[1].lower(),
            )
            srts = sorted(
                (
                    doc_path_set
                    for doc_path_set in file_paths[Category.DOCUMENT]
                    if doc_path_set[2] == "srt" and want_srt
                ),
                key=lambda x: x[1].lower(),
            )

            if pdfs:
                pdf_out_path = _concat_out_path("concatenated.pdf")
                total_pdfs = len(pdfs)
                doc = pypdf.open()
                try:
                    for i, doc_path_set in enumerate(pdfs):
                        self.prog_logger.update_shared(
                            f"PDF {i + 1}/{total_pdfs}", i, total_pdfs
                        )
                        pdf_path = self.file_handler.join_back(doc_path_set)
                        pdf_document = pypdf.open(pdf_path)
                        try:
                            doc.insert_pdf(pdf_document)
                        finally:
                            pdf_document.close()
                    doc.save(pdf_out_path)
                finally:
                    doc.close()
                concat_pdfs = list(pdfs)

            if srts:
                srt_out_path = _concat_out_path("concatenated_subtitles.srt")
                total_srts = len(srts)
                combined = []
                offset = 0
                for i, doc_path_set in enumerate(srts):
                    self.prog_logger.update_shared(
                        f"processing SRT {i + 1}/{total_srts}", i, total_srts
                    )
                    srt_path = self.file_handler.join_back(doc_path_set)
                    with open(srt_path, "r", encoding="utf-8-sig") as srt_file:
                        srt_content = srt_file.read()
                    entries = _parse_srt_entries(srt_content)
                    for start, end, text in entries:
                        combined.append((start + offset, end + offset, text))
                    if entries:
                        offset += max(end for _, end, _ in entries)
                with open(srt_out_path, "w", encoding="utf-8") as srt_file:
                    blocks = [
                        f"{i}\n"
                        f"{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end)}\n"
                        + "\n".join(text)
                        for i, (start, end, text) in enumerate(combined, 1)
                    ]
                    srt_file.write("\n\n".join(blocks) + "\n" if blocks else "")
                concat_srts = list(srts)

        consumed_groups = [
            (concat_audios, audio_out_path),
            (concat_movies, video_out_path),
            (concat_images, gif_out_path),
            (concat_pdfs, pdf_out_path),
            (concat_srts, srt_out_path),
        ]
        total_categories = sum(len(files) for files, _ in consumed_groups)

        if total_categories == 0:
            detail = f" for format '{format}'" if format is not None else ""
            self.event_logger.warning(
                f"[!] concat: nothing to concatenate{detail} - "
                f"{lang.get_translation('skipping', self.locale)}"
            )
            return

        processed_files = 0

        for files, out_path in consumed_groups:
            # Skip branches that did not run / produced nothing
            if not files or out_path is None:
                continue
            for i, file_path in enumerate(files):
                self.prog_logger.update_shared(
                    f"post-processing files ({processed_files + 1}/{total_categories})",
                    processed_files,
                    total_categories,
                )

                self.file_handler.post_process(
                    file_path, out_path, self.delete, show_status=(i == 0)
                )
                processed_files += 1

        self.event_logger.info(
            f"[+] {lang.get_translation('concat_success', self.locale)}"
        )

    def merge(self, file_paths: dict, across: bool = False) -> None:
        # For movie files and equally named audio file, merge them together under same name
        # (movie with audio with '_merged' addition to name)
        # If only a video file is provided, look for a matching audio file in the same directory
        found_audio = False
        audio_exts = list(self._supported_formats[Category.AUDIO].keys())

        try:
            total_movies = len(file_paths[Category.MOVIE])
        except KeyError:
            end_with_msg(
                event_logger=self.event_logger,
                exception=None,
                msg=f"[!] {lang.get_translation('error', self.locale)}: {lang.get_translation('merge_advice', self.locale)}.",
            )

        processed_movies = 0
        audio_index = {}
        for audio_set in file_paths[Category.AUDIO]:
            key = audio_set[1] if across else (audio_set[0], audio_set[1])
            audio_index.setdefault(key, audio_set)
        audio_members = set(file_paths[Category.AUDIO])

        for movie_path_set in file_paths[Category.MOVIE]:
            self.prog_logger.update_shared(
                f"merging video {processed_movies + 1}/{total_movies}",
                processed_movies,
                total_movies,
            )

            # Try to find a corresponding audio file in the input set
            # (e.g. "-1 path1 -2 path2 -n pathn")
            audio_fit = audio_index.get(
                movie_path_set[1] if across else (movie_path_set[0], movie_path_set[1])
            )

            # If not found, look for a matching audio file in the video's directory
            if audio_fit is None:
                video_dir = movie_path_set[0]
                video_basename = movie_path_set[1]
                for ext in audio_exts:
                    candidate = (video_dir, video_basename, ext)
                    if os.path.isfile(self.file_handler.join_back(candidate)):
                        audio_fit = candidate
                        break

            if (
                audio_fit is None
                and total_movies == 1
                and len(file_paths[Category.AUDIO]) == 1
            ):
                audio_fit = file_paths[Category.AUDIO][0]

            if audio_fit is not None:
                found_audio = True
                audio = None
                video = None
                merged = None
                target_format = getattr(self, "target_format", None)
                if target_format not in self._supported_formats[Category.MOVIE]:
                    target_format = movie_path_set[2]
                codec = self._supported_formats[Category.MOVIE][target_format][0]
                try:
                    video = VideoFileClip(self.file_handler.join_back(movie_path_set))
                    audio = AudioFileClip(self.file_handler.join_back(audio_fit))
                    merged = video.with_audio(audio)
                    resolution = getattr(self, "resolution", None)
                    if resolution is not None:
                        merged = merged.resized(
                            new_size=parse_resolution(resolution)
                        )
                    merged_out_path = self.file_handler._resolve_output_file_conflict(
                        os.path.join(
                            self.output,
                            f"{movie_path_set[1]}_merged.{target_format}",
                        )
                    )
                    merged.write_videofile(
                        merged_out_path,
                        fps=effective_fps(merged.fps, self.framerate),
                        codec=codec,
                        ffmpeg_params=_quality_ffmpeg_params(
                            codec, getattr(self, "quality", None)
                        ),
                        logger=self.prog_logger,
                    )
                except Exception as e:
                    # Handle errors gracefully and update progress logger
                    if hasattr(self.prog_logger, "set_error"):
                        self.prog_logger.set_error(
                            f"Error merging {movie_path_set[1]}: {str(e)}"
                        )
                    raise
                finally:
                    for clip in (merged, video, audio):
                        if clip is not None:
                            try:
                                clip.close()
                            except Exception:
                                pass

                self.file_handler.post_process(
                    movie_path_set, merged_out_path, self.delete
                )
                # Only delete audio file if it was in input set, not if just found in dir
                if audio_fit in audio_members:
                    self.file_handler.post_process(
                        audio_fit, merged_out_path, self.delete, show_status=False
                    )

            processed_movies += 1

        if not found_audio:
            self.event_logger.warning(
                f"[!] {lang.get_translation('no_audio_movie_match', self.locale)}"
            )

        # Final prog update
        self.prog_logger.update_shared("merge completed", total_movies, total_movies)
