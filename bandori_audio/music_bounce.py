"""Music bounce UI capabilities. The Rust host owns the level publisher."""
import sys

MUSIC_BOUNCE_KEY = "music_bounce_enabled"


def music_bounce_supported() -> bool:
    return sys.platform == "win32"
