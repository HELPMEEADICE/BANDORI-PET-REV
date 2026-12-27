import base64
import io
import unittest
from unittest.mock import patch

from PIL import Image

from bandori_platform import screen_capture as screen
from bandori_platform.screen_capture import _int


class ScreenCaptureTest(unittest.TestCase):
    def test_integer_conversion_rounds_normal_values(self):
        self.assertEqual(13, _int(12.6, 100))

    def test_integer_conversion_tolerates_infinite_value(self):
        self.assertEqual(1280, _int(float("inf"), 1280))

    def test_half_values_round_to_even(self):
        self.assertEqual([2, 4, -2], [_int(n) for n in (2.5, 3.5, -2.5)])

    def test_grab_is_guarded_and_result_is_a_png_with_source_dimensions(self):
        for size, limit, expected in (
            ((128, 96), 640, (128, 96)),
            ((1920, 1080), float("nan"), (1280, 720)),
            ((1080, 1920), -1, (360, 640)),
            ((3840, 2160), 10000, (1920, 1080)),
            ((4480, 1440), 1280, (1280, 411)),
        ):
            calls = []

            def grab(**kwargs):
                calls.append("grab")
                return Image.new("RGB", size, (17, 127, 243))

            with patch.object(screen.ImageGrab, "grab", grab), patch.object(
                screen, "desktop_bounds", return_value=(0, 0, *size)
            ):
                result = screen.capture_screenshot_data_url(limit, before_grab=lambda: calls.append("check"))
            self.assertEqual(["check", "grab"], calls)
            self.assertEqual((*expected, *size), result[1:])
            prefix, payload = result[0].split(",", 1)
            self.assertEqual("data:image/png;base64", prefix)
            with Image.open(io.BytesIO(base64.b64decode(payload, validate=True))) as decoded:
                self.assertEqual(expected, decoded.size)
                self.assertEqual((17, 127, 243), decoded.getpixel((0, 0)))

    def test_revocation_prevents_grab_and_capture_errors_are_sanitized(self):
        def revoke():
            raise PermissionError("revoked")

        with patch.object(screen.ImageGrab, "grab", side_effect=OSError("private")) as grab:
            with self.assertRaisesRegex(PermissionError, "^revoked$"):
                screen.capture_screenshot_data_url(before_grab=revoke)
            grab.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "^Screen capture unavailable$"):
                screen.capture_screenshot_data_url()
            grab.assert_called_once()


if __name__ == "__main__":
    unittest.main()
