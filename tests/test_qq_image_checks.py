"""No external media or model requests."""
import importlib.util
import io
from pathlib import Path
from threading import Event
import unittest

from PIL import Image


spec = importlib.util.spec_from_file_location("checks", Path(__file__).parents[1] / "utils/qq_image_checks.py")
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)


class QQImageTests(unittest.TestCase):
    def encode(self, fmt):
        buf = io.BytesIO()
        with Image.new("RGB", (12, 12), "blue") as im:
            im.save(buf, fmt)
        return buf.getvalue()

    def test_decodes_supported_formats_and_rejects_truncated_images(self):
        for fmt in ("JPEG", "PNG", "GIF", "WEBP"):
            with self.subTest(fmt=fmt):
                data = self.encode(fmt)
                self.assertEqual(checks.verify_image(data, Event()), "image/" + fmt.lower())
                with self.assertRaises(checks.InvalidImage):
                    checks.verify_image(data[:12], Event())

    def test_jpeg_tail_and_cancellation(self):
        data = self.encode("JPEG")
        self.assertEqual(checks.verify_image(data + b"x" * 4096, Event()), "image/jpeg")
        for unsafe in (data[:-2], data + b"x" * 4097):
            with self.assertRaises(checks.InvalidImage):
                checks.verify_image(unsafe, Event())
        stop = Event()
        stop.set()
        with self.assertRaises(checks.InvalidImage):
            checks.verify_image(data, stop)
