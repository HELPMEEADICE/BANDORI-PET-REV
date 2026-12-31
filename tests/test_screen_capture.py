"""Synthetic pixels through the actual developer binding, without screen access.

pet-screen covers limit rounding, desktop fallback and acquisition failures.
chat-services checks authorization under the lock and across layout changes.
"""
import base64
import io

import pytest
from PIL import Image

from bandori_core import _pet_screen as native


@pytest.mark.parametrize("size, limit, expected", [
    ((128, 96), 640, (128, 96)),
    ((1920, 1080), 1280, (1280, 720)),
    ((1080, 1920), 640, (360, 640)),
    ((3840, 2160), 1920, (1920, 1080)),
    ((4480, 1440), 1280, (1280, 411)),
])
def test_encoded_png_retains_source_dimensions_color_and_limit(size, limit, expected):
    rgb = bytes((17, 127, 243)) * (size[0] * size[1])
    url, metadata = native._from_rgb(*size, rgb, (0, 0, *size), limit).encode()
    assert metadata.desktop == (0, 0, *size)
    assert metadata.original == size
    assert metadata.output == expected
    prefix, payload = url.split(",", 1)
    assert prefix == "data:image/png;base64"
    with Image.open(io.BytesIO(base64.b64decode(payload, validate=True))) as decoded:
        assert expected == decoded.size
        assert (17, 127, 243) == decoded.getpixel((0, 0))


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


def test_rejects_invalid_dimensions_and_short_pixel_buffers():
    for w, h in ((0, 1), (1, 0), (-1, 10), (2**32-1, 2**32-1), (10**80, 1)):
        with pytest.raises((ValueError, OverflowError)):
            native.output_size(w, h, 640)
    with pytest.raises(ValueError):
        native._from_rgb(5, 6, b"short", (0, 0, 5, 6), 640)
