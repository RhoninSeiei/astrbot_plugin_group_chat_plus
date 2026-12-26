"""Validate QQ history bytes before attaching a temporary image to a chat turn."""
from __future__ import annotations

import importlib
import io
import threading


class InvalidImage(ValueError):
    """No source URL or payload in failures."""

    def __init__(self, reason, *, detail=""):
        super().__init__(detail or reason)


_MAX_IMAGE_DIMENSION = 16384
_MAX_FRAME_PIXELS = 25_000_000
_MAX_ANIMATION_FRAMES = 64
_MAX_TOTAL_FRAME_PIXELS = 50_000_000
_MAX_JPEG_TRAILING_BYTES = 4096


def _mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise InvalidImage("invalid_image", detail="signature")


def _check_cancel(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise InvalidImage("file_unavailable")


def _gif_container(data, cancel):
    """Bounded GIF structure scan without decoding or dropping any frame."""
    if len(data) < 14:
        raise InvalidImage('invalid_image')
    width, height = int.from_bytes(data[6:8], 'little'), int.from_bytes(data[8:10], 'little')
    pos = 13 + (3 * (2 ** ((data[10] & 7) + 1)) if data[10] & 128 else 0)
    frames = 0
    while pos < len(data):
        _check_cancel(cancel)
        marker = data[pos]; pos += 1
        if marker == 0x3b:
            if pos != len(data) or not frames or not width or not height:
                raise InvalidImage('invalid_image')
            return width, height, frames
        if marker == 0x21:
            if pos >= len(data): raise InvalidImage('invalid_image')
            pos += 1  # Extension label, then size-prefixed data blocks.
        elif marker == 0x2c:
            if pos + 9 > len(data): raise InvalidImage('invalid_image')
            left, top = int.from_bytes(data[pos:pos+2], 'little'), int.from_bytes(data[pos+2:pos+4], 'little')
            fw, fh = int.from_bytes(data[pos+4:pos+6], 'little'), int.from_bytes(data[pos+6:pos+8], 'little')
            if not fw or not fh: raise InvalidImage('invalid_image')
            flags=data[pos+8];pos += 9
            width=max(width,left+fw);height=max(height,top+fh)
            if flags & 128: pos += 3 * (2 ** ((flags & 7) + 1))
            if pos >= len(data) or not 2 <= data[pos] <= 8:
                raise InvalidImage('invalid_image')
            pos += 1;frames += 1
        else:
            raise InvalidImage('invalid_image')
        while True:
            _check_cancel(cancel)
            if pos >= len(data): raise InvalidImage('invalid_image')
            size=data[pos];pos += 1
            if not size: break
            pos += size
            if pos > len(data): raise InvalidImage('invalid_image')
    raise InvalidImage('invalid_image')


def _jpeg_end(data: bytes, cancel: threading.Event) -> int:
    """Locate a real JPEG EOI, skipping marker payloads and stuffed scan bytes.

    Searching with rfind alone accepts a false EOI inside APP metadata when the
    actual entropy stream is truncated. JPEG permits trailing application bytes;
    callers bound them separately and must still decode the complete image.
    """
    pos = 2
    scanning = seen_scan = False
    while pos < len(data):
        _check_cancel(cancel)
        if scanning:
            marker_pos = data.find(b"\xff", pos)
            if marker_pos < 0:
                break
        else:
            marker_pos = pos
            if data[marker_pos] != 0xff:
                raise InvalidImage('invalid_image', detail='jpeg_container')
        cursor = marker_pos + 1
        while cursor < len(data) and data[cursor] == 0xff:
            if (cursor - marker_pos) % 4096 == 0:
                _check_cancel(cancel)
            cursor += 1
        if cursor >= len(data):
            break
        marker = data[cursor]
        next_pos = cursor + 1
        if scanning and (marker == 0x00 or 0xd0 <= marker <= 0xd7 or marker == 0x01):
            pos = next_pos
            continue
        scanning = False
        if marker == 0xd9:
            if not seen_scan:
                raise InvalidImage('invalid_image', detail='jpeg_container')
            return next_pos
        if marker in {0x00, 0xd8} or 0xd0 <= marker <= 0xd7 or marker < 0xc0 and marker != 0x01:
            raise InvalidImage('invalid_image', detail='jpeg_container')
        if marker == 0x01:  # Standalone TEM marker.
            pos = next_pos
            continue
        if next_pos + 2 > len(data):
            break
        length = int.from_bytes(data[next_pos:next_pos + 2], 'big')
        if length < 2:
            raise InvalidImage('invalid_image', detail='jpeg_container')
        if next_pos + length > len(data):
            break
        pos = next_pos + length
        if marker == 0xda:
            scanning = seen_scan = True
    raise InvalidImage('invalid_image', detail='jpeg_missing_eoi')


def verify_image(data: bytes, cancel: threading.Event) -> str:
    """Verify containers and decode within budget, retaining encoded bytes.

    Pillow's verify() does not decode JPEG/GIF pixel streams, so a second open
    loads frames only after checking canvas and cumulative decode bounds. No
    Pillow globals are changed; animated images are never reduced to one frame.
    """
    mime = _mime(data)
    _check_cancel(cancel)
    try:
        image_module = importlib.import_module("PIL.Image")
    except ImportError:
        raise InvalidImage("image_verifier_unavailable") from None
    try:
        # Preserve bounded JPEG application trailers; terminal EOI must belong
        # to the actual marker stream, and trailer recovery requires pixel load.
        jpeg_trailing = len(data) - _jpeg_end(data, cancel) if mime == 'image/jpeg' else 0
        if jpeg_trailing > _MAX_JPEG_TRAILING_BYTES:
            raise InvalidImage('invalid_image', detail='jpeg_trailing_limit')
        if ((mime == "image/gif" and not data.endswith(b";"))
                or (mime == "image/webp" and int.from_bytes(data[4:8], "little") + 8 != len(data))):
            raise InvalidImage("invalid_image")

        def check_size(image):
            width, height = image.size
            pixels = width * height
            if width <= 0 or height <= 0 or max(width, height) > _MAX_IMAGE_DIMENSION:
                raise InvalidImage("image_too_large", detail='dimension_limit')
            if pixels > _MAX_FRAME_PIXELS:
                raise InvalidImage('image_too_large', detail='pixel_limit')
            return pixels

        formats = ["PNG", "JPEG", "GIF", "WEBP"]
        with image_module.open(io.BytesIO(data), formats=formats) as image:
            if image_module.MIME.get(image.format) != mime:
                raise InvalidImage("invalid_image", detail='mime_mismatch')
            if mime == 'image/gif':
                width, height, frames = _gif_container(data, cancel)
            else:
                width, height = image.size
                frames = getattr(image, 'n_frames', 1)
            if width <= 0 or height <= 0 or frames <= 0:
                raise InvalidImage('invalid_image')
            image.verify()
        # A history attachment must be fully decoded within the pixel budget.
        _check_cancel(cancel)
        if (max(width, height) > _MAX_IMAGE_DIMENSION or width * height > _MAX_FRAME_PIXELS
                or frames > _MAX_ANIMATION_FRAMES or width * height * frames > _MAX_TOTAL_FRAME_PIXELS):
            raise InvalidImage('image_too_large')
        _check_cancel(cancel)
        with image_module.open(io.BytesIO(data), formats=formats) as image:
            total_pixels = 0
            for frame in range(_MAX_ANIMATION_FRAMES):
                _check_cancel(cancel)
                if frame:
                    try:
                        image.seek(frame)
                    except EOFError:
                        return mime
                total_pixels += check_size(image)
                if total_pixels > _MAX_TOTAL_FRAME_PIXELS:
                    raise InvalidImage("image_too_large", detail='animation_pixels')
                image.load()
            _check_cancel(cancel)
            try:
                image.seek(_MAX_ANIMATION_FRAMES)
            except EOFError:
                return mime
            raise InvalidImage("image_too_large", detail='animation_frames')
    except InvalidImage:
        raise
    except Exception:
        raise InvalidImage("invalid_image", detail='decoder_error') from None
