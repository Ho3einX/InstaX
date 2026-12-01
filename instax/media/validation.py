"""Media validation against Instagram publishing limits.

Image dimensions come from Pillow when it is installed, otherwise from a small
pure-Python JPEG/PNG header reader. Video duration and dimensions come from a
pure-Python MP4/MOV box parser (``mvhd`` + video ``tkhd``), so no ffmpeg is
needed to validate.

The limits are Instagram's documented publishing limits at the time of writing
(content publishing API). Instagram changes them; override them with
:class:`MediaLimits` if needed.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from instax.exceptions import MediaValidationError

MB = 1024 * 1024


@dataclass(frozen=True)
class MediaLimits:
    photo_formats: tuple[str, ...] = (".jpg", ".jpeg", ".png", ".webp")
    photo_max_bytes: int = 8 * MB
    photo_min_width: int = 320
    photo_max_width_hint: int = 1440
    photo_min_aspect: float = 4 / 5  # portrait 4:5
    photo_max_aspect: float = 1.91  # landscape 1.91:1
    video_formats: tuple[str, ...] = (".mp4", ".mov")
    video_max_bytes: int = 650 * MB
    video_min_duration: float = 3.0
    video_max_duration: float = 60 * 60.0
    video_min_aspect: float = 4 / 5
    video_max_aspect: float = 16 / 9
    reel_max_bytes: int = 1024 * MB
    reel_min_duration: float = 3.0
    reel_max_duration: float = 15 * 60.0
    reel_min_aspect: float = 0.01
    reel_max_aspect: float = 10.0
    reel_recommended_aspect: float = 9 / 16
    carousel_min_items: int = 2
    carousel_max_items: int = 10
    caption_max_chars: int = 2200
    caption_max_hashtags: int = 30
    caption_max_mentions: int = 20


DEFAULT_LIMITS = MediaLimits()


@dataclass
class MediaInfo:
    path: str
    kind: str
    size: int
    format: str
    width: int | None = None
    height: int | None = None
    duration: float | None = None

    @property
    def aspect(self) -> float | None:
        if self.width and self.height:
            return self.width / self.height
        return None


@dataclass
class ValidationReport:
    info: MediaInfo
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def raise_for_problems(self) -> None:
        if self.problems:
            raise MediaValidationError(f"{self.info.path}: " + "; ".join(self.problems), problems=list(self.problems))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": self.problems,
            "warnings": self.warnings,
            "path": self.info.path,
            "kind": self.info.kind,
            "size": self.info.size,
            "format": self.info.format,
            "width": self.info.width,
            "height": self.info.height,
            "duration": self.info.duration,
        }


# --------------------------------------------------------------------------- image headers
def _image_size_pillow(path: Path) -> tuple[int, int] | None:
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None


def _image_size_headers(path: Path) -> tuple[int, int] | None:
    with open(path, "rb") as fh:
        head = fh.read(26)
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            w, h = struct.unpack(">II", head[16:24])
            return int(w), int(h)
        if head[:2] != b"\xff\xd8":
            return None
        fh.seek(2)
        while True:
            marker = fh.read(2)
            if len(marker) < 2 or marker[0] != 0xFF:
                return None
            code = marker[1]
            if code in (0xD8, 0x01) or 0xD0 <= code <= 0xD7:
                continue
            seg_len_raw = fh.read(2)
            if len(seg_len_raw) < 2:
                return None
            seg_len = struct.unpack(">H", seg_len_raw)[0]
            if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                data = fh.read(5)
                h, w = struct.unpack(">HH", data[1:5])
                return int(w), int(h)
            fh.seek(seg_len - 2, os.SEEK_CUR)


def image_size(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    p = Path(path)
    return _image_size_pillow(p) or _image_size_headers(p)


# --------------------------------------------------------------------------- mp4 parser
_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"udta"}


def _iter_boxes(fh: BinaryIO, start: int, end: int) -> Any:
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            return
        size, btype = struct.unpack(">I4s", header)
        hlen = 8
        if size == 1:
            size = struct.unpack(">Q", fh.read(8))[0]
            hlen = 16
        elif size == 0:
            size = end - pos
        if size < hlen:
            return
        yield btype, pos + hlen, pos + size
        pos += size


def mp4_metadata(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Return ``{"duration": seconds, "width": px, "height": px}`` from an MP4/MOV file."""
    result: dict[str, Any] = {"duration": None, "width": None, "height": None}
    p = Path(path)
    end = p.stat().st_size
    with open(p, "rb") as fh:
        for btype, body, box_end in _iter_boxes(fh, 0, end):
            if btype != b"moov":
                continue
            for sub, sbody, send in _iter_boxes(fh, body, box_end):
                if sub == b"mvhd":
                    fh.seek(sbody)
                    version = fh.read(1)[0]
                    fh.read(3)
                    if version == 1:
                        fh.read(16)
                        timescale, duration = struct.unpack(">IQ", fh.read(12))
                    else:
                        fh.read(8)
                        timescale, duration = struct.unpack(">II", fh.read(8))
                    if timescale:
                        result["duration"] = duration / timescale
                elif sub == b"trak":
                    dims = _trak_video_dims(fh, sbody, send)
                    if dims and result["width"] is None:
                        result["width"], result["height"] = dims
    return result


def _trak_video_dims(fh: BinaryIO, start: int, end: int) -> tuple[int, int] | None:
    dims: tuple[int, int] | None = None
    is_video = False
    for btype, body, box_end in _iter_boxes(fh, start, end):
        if btype == b"tkhd":
            fh.seek(body)
            version = fh.read(1)[0]
            skip = 3 + (32 if version == 1 else 20) + 8 + 8 + 36
            fh.seek(body + 1 + skip)
            w, h = struct.unpack(">II", fh.read(8))
            dims = (w >> 16, h >> 16)
        elif btype == b"mdia":
            for sub, sbody, _send in _iter_boxes(fh, body, box_end):
                if sub == b"hdlr":
                    fh.seek(sbody + 8)
                    is_video = fh.read(4) == b"vide"
    if is_video and dims and dims[0] and dims[1]:
        return dims
    return None


# --------------------------------------------------------------------------- validators
def _basic(path: str | os.PathLike[str], kind: str, formats: tuple[str, ...]) -> ValidationReport:
    p = Path(path)
    info = MediaInfo(path=str(p), kind=kind, size=0, format=p.suffix.lower())
    report = ValidationReport(info)
    if not p.exists() or not p.is_file():
        report.problems.append("file does not exist")
        return report
    info.size = p.stat().st_size
    if info.size == 0:
        report.problems.append("file is empty")
    if info.format not in formats:
        report.problems.append(f"unsupported format {info.format or '(none)'}; allowed: {', '.join(formats)}")
    return report


def validate_photo(path: str | os.PathLike[str], limits: MediaLimits = DEFAULT_LIMITS) -> ValidationReport:
    report = _basic(path, "photo", limits.photo_formats)
    if report.problems:
        return report
    info = report.info
    if info.size > limits.photo_max_bytes:
        report.problems.append(f"photo is {info.size / MB:.1f} MB; limit {limits.photo_max_bytes / MB:.0f} MB")
    size = image_size(info.path)
    if size is None:
        report.warnings.append("could not read image dimensions (install Pillow for full checks)")
        return report
    info.width, info.height = size
    aspect = info.aspect or 0
    if info.width < limits.photo_min_width:
        report.problems.append(f"width {info.width}px is below {limits.photo_min_width}px")
    if not (limits.photo_min_aspect - 0.01 <= aspect <= limits.photo_max_aspect + 0.01):
        report.problems.append(
            f"aspect ratio {aspect:.2f} outside {limits.photo_min_aspect:.2f}-{limits.photo_max_aspect:.2f} "
            "(4:5 portrait to 1.91:1 landscape)"
        )
    if info.width > limits.photo_max_width_hint:
        report.warnings.append(f"width {info.width}px will be downscaled by Instagram to 1080px")
    return report


def _validate_video(
    path: str | os.PathLike[str],
    kind: str,
    max_bytes: int,
    min_d: float,
    max_d: float,
    min_a: float,
    max_a: float,
    limits: MediaLimits,
) -> ValidationReport:
    report = _basic(path, kind, limits.video_formats)
    if report.problems:
        return report
    info = report.info
    if info.size > max_bytes:
        report.problems.append(f"{kind} is {info.size / MB:.0f} MB; limit {max_bytes / MB:.0f} MB")
    try:
        meta = mp4_metadata(info.path)
    except (OSError, struct.error, IndexError) as exc:
        report.warnings.append(f"could not parse video container: {exc}")
        return report
    info.duration, info.width, info.height = meta["duration"], meta["width"], meta["height"]
    if info.duration is None:
        report.warnings.append("could not read video duration")
    elif not (min_d <= info.duration <= max_d):
        report.problems.append(f"duration {info.duration:.1f}s outside {min_d:.0f}-{max_d:.0f}s")
    aspect = info.aspect
    if aspect is None:
        report.warnings.append("could not read video dimensions")
    elif not (min_a - 0.01 <= aspect <= max_a + 0.01):
        report.problems.append(f"aspect ratio {aspect:.2f} outside {min_a:.2f}-{max_a:.2f}")
    return report


def validate_video(path: str | os.PathLike[str], limits: MediaLimits = DEFAULT_LIMITS) -> ValidationReport:
    return _validate_video(
        path,
        "video",
        limits.video_max_bytes,
        limits.video_min_duration,
        limits.video_max_duration,
        limits.video_min_aspect,
        limits.video_max_aspect,
        limits,
    )


def validate_reel(path: str | os.PathLike[str], limits: MediaLimits = DEFAULT_LIMITS) -> ValidationReport:
    report = _validate_video(
        path,
        "reel",
        limits.reel_max_bytes,
        limits.reel_min_duration,
        limits.reel_max_duration,
        limits.reel_min_aspect,
        limits.reel_max_aspect,
        limits,
    )
    aspect = report.info.aspect
    if aspect is not None and abs(aspect - limits.reel_recommended_aspect) > 0.02:
        report.warnings.append(f"reels look best at 9:16 (0.56); this video is {aspect:.2f}")
    return report


def validate_carousel(
    paths: list[str | os.PathLike[str]], limits: MediaLimits = DEFAULT_LIMITS
) -> list[ValidationReport]:
    reports: list[ValidationReport] = []
    if not (limits.carousel_min_items <= len(paths) <= limits.carousel_max_items):
        dummy = ValidationReport(MediaInfo(path="carousel", kind="carousel", size=0, format=""))
        dummy.problems.append(
            f"carousel needs {limits.carousel_min_items}-{limits.carousel_max_items} items, got {len(paths)}"
        )
        reports.append(dummy)
    for p in paths:
        suffix = Path(p).suffix.lower()
        reports.append(validate_video(p, limits) if suffix in limits.video_formats else validate_photo(p, limits))
    return reports


def validate_media(kind: str, path: Any, limits: MediaLimits = DEFAULT_LIMITS) -> list[ValidationReport]:
    """Validate by kind (photo, video, reel, carousel); returns one report per file."""
    if kind == "photo":
        return [validate_photo(path, limits)]
    if kind == "video":
        return [validate_video(path, limits)]
    if kind == "reel":
        return [validate_reel(path, limits)]
    if kind == "carousel":
        return validate_carousel(list(path), limits)
    raise ValueError(f"unknown media kind {kind!r}")
