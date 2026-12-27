import base64
import io
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from PIL import Image

from bandori_core import _pet_screen as native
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

            def grab(limit):
                calls.append("grab")
                return native._from_rgb(*size, bytes((17, 127, 243)) * (size[0] * size[1]), (0, 0, *size), limit)

            with patch.object(native, "grab", grab):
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

        with patch.object(native, "grab", side_effect=OSError("private")) as grab:
            with self.assertRaisesRegex(PermissionError, "^revoked$"):
                screen.capture_screenshot_data_url(before_grab=revoke)
            grab.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "^Screen capture unavailable$"):
                screen.capture_screenshot_data_url()
            grab.assert_called_once()


def test_snapshot_preserves_retina_dimensions_origin_and_ties_to_even():
    data = bytes(range(27))
    frame = native._from_rgb(3, 3, data, (-3, -2, 6, 8), 640)
    _, shot = frame.encode()
    assert shot.desktop == (-3, -2, 6, 8)
    assert shot.output == shot.original == (3, 3)
    assert shot.map(0, 0) == (-3, -2)
    assert shot.map(1, 1) == (-1, 2)
    assert shot.map(2, 2) == (2, 5)
    with pytest.raises(RuntimeError):
        frame.encode()
    for point in ((3, 0), (-1, 1), (0, 3), (10**80, 0), (float("nan"), 0), (0, float("inf"))):
        with pytest.raises((ValueError, TypeError, OverflowError)):
            shot.map(*point)


def test_rejects_invalid_dimensions_and_keeps_bounds_fallback():
    for w, h in ((0, 1), (1, 0), (-1, 10), (2**32-1, 2**32-1), (10**80, 1)):
        with pytest.raises((ValueError, OverflowError)):
            native.output_size(w, h, 640)
    with pytest.raises(ValueError):
        native._from_rgb(5, 6, b"short", (0, 0, 5, 6), 640)
    with patch.object(native, "desktop_bounds", side_effect=RuntimeError):
        assert screen.desktop_bounds(0, 25) == (0, 0, 1, 25)
    with patch.object(native, "desktop_bounds", return_value=(-1920, -900, 3840, 1980)):
        assert screen.desktop_bounds(5, 6) == (-1920, -900, 3840, 1980)


def test_consent_is_checked_inside_the_lock_after_waiting(monkeypatch):
    entered = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    calls = []

    def grab(limit):
        assert screen._SCREENSHOT_LOCK.locked()
        calls.append(limit)
        entered.set()
        assert release.wait(5)
        return native._from_rgb(1, 1, bytes(3), (0, 0, 1, 1), limit)

    def denied():
        assert screen._SCREENSHOT_LOCK.locked()
        raise TimeoutError

    def second():
        waiting.set()
        screen.capture_screenshot_data_url(640, before_grab=denied)

    monkeypatch.setattr(native, "grab", grab)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(screen.capture_screenshot_data_url)
        assert entered.wait(5)
        task = pool.submit(second)
        assert waiting.wait(5)
        release.set()
        assert first.result(timeout=5)[1:] == (1, 1, 1, 1)
        with pytest.raises(TimeoutError):
            task.result(timeout=5)
    assert calls == [1280]


if __name__ == "__main__":
    unittest.main()
