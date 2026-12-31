"""Shared paths for renderer smoke tests with a disposable model cache."""
from pathlib import Path


def model_spec(root: Path, spec: str) -> str:
    """Resolve the archive file independently of its internal member name."""
    path, delimiter, member = spec.partition("::")
    return str((root / path).resolve()) + delimiter + member


def opaque_point(path, width, height):
    """Select a stable opaque texel using only the renderer's own frame."""
    from PIL import Image, ImageFilter

    with Image.open(path) as frame:
        alpha = frame.getchannel("A")
        bounds = alpha.getbbox()
        assert bounds, "empty GPU snapshot"
        mask = alpha.filter(ImageFilter.MinFilter(5))
        cx, cy = (bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2
        values = mask.load()
        candidates = ((x, y) for y in range(bounds[1], bounds[3], 2)
                      for x in range(bounds[0], bounds[2], 2) if values[x, y] > 180)
        x, y = min(candidates, key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)
        return round(x * width / frame.width), round(y * height / frame.height)
