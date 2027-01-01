"""Native Wayland integration for BandoriPet.

The package deliberately keeps environment detection importable without Qt so
entry points can select the Wayland QPA plugin before importing PySide6.
"""

from .environment import (
    WaylandStartupError,
    configure_native_wayland,
    detect_compositor,
    is_wayland_session,
    verify_native_wayland_qpa,
)

HYPRLAND_POINTER_CONSENT_KEY = "wayland_hyprland_global_pointer_allowed"

__all__ = [
    "HYPRLAND_POINTER_CONSENT_KEY",
    "WaylandStartupError",
    "configure_native_wayland",
    "detect_compositor",
    "is_wayland_session",
    "verify_native_wayland_qpa",
]
