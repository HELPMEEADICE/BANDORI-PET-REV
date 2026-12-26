"""Replay the pre-migration Qt widget and the native renderer at identical times."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
TIMES = (0, 10, 25, 50, 75, 90, 100)


def items(lang="zh_CN"):
    strings = json.loads((ROOT / "lang" / (lang + ".json")).read_text("utf-8"))
    return [
        dict(action=name, glyph=glyph, label=strings["PetWindow.radial_" + name],
             color=color, enabled=True)
        for name, glyph, color in [
            ("chat", "💬", [138, 43, 226]), ("costume", "👗", [220, 50, 120]),
            ("motion", "🎬", [30, 144, 255]), ("pixel", "2D", [124, 92, 210]),
        ]
    ]


def cases():
    for phase, duration in [("open", 180), ("close", 120), ("lock", 180)]:
        for pct in TIMES:
            yield f"{phase}-{pct}", dict(phase=phase, ms=round(duration * pct / 100), items=items())
    for index in range(5):
        yield f"hover-{index}", dict(hover=index, items=items())
    for language in ("ja", "en_US", "ko", "zh_TW", "ru_RU"):
        yield language, dict(items=items(language), locked=True, character_id="arisa")
    yield "three", dict(items=items()[:3])
    yield "plugin", dict(items=items() + [dict(action="plugin:a:b", label="Plugin", glyph="A+",
                                                color=[91, 91, 116], enabled=False)])


def capture_qt(legacy, dest, scale):
    os.environ["QT_SCALE_FACTOR"] = str(scale / float(os.environ.get("RADIAL_SYSTEM_DPR", "1")))
    sys.path.insert(0, str(legacy.resolve()))
    import radial_menu_process as legacy_app
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    assert abs(app.primaryScreen().devicePixelRatio() - scale) < 0.001
    dest.mkdir(parents=True, exist_ok=True)
    for name, case in cases():
        widget = legacy_app._build_menu(case, [])
        widget.show_at(QPoint(250, 250))
        widget._outside_click_timer.stop()
        widget._anim_group.setCurrentTime(case["ms"] if case.get("phase") == "open" else 180)
        if case.get("phase") == "close":
            widget.dismiss()
            widget._anim_group.setCurrentTime(case["ms"])
        if case.get("phase") == "lock":
            widget._toggle_locked()
            widget._lock_anim.setCurrentTime(case["ms"])
        for i, button in enumerate(widget._items):
            button.widget._hover = case.get("hover") == i
        widget._center_hover = case.get("hover") == len(widget._items)
        size = round(380 * scale)
        frame = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        frame.setDevicePixelRatio(scale)
        frame.fill(0)
        if widget.isVisible():
            frame = widget.grab().toImage()
        assert frame.save(str(dest / (name + ".png")))
        case.update(scale=scale, character_id=case.get("character_id", "kasumi"))
        metadata = dict(case=case, positions=[[p.widget.x(), p.widget.y()] for p in widget._items],
                        opacity=widget._items[0].opacity_effect.opacity(),
                        center=[widget._center_scale, widget._center_opacity], locked=widget.locked)
        (dest / (name + ".json")).write_text(json.dumps(metadata, ensure_ascii=False), "utf-8")
        widget.close()
        widget.deleteLater()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / ".cache" / "radial")
    parser.add_argument("--scale", type=float)
    args = parser.parse_args()
    if args.scale:
        capture_qt(args.legacy, args.out / str(args.scale) / "qt", args.scale)
        return
    if args.legacy:
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        os.environ["RADIAL_SYSTEM_DPR"] = str(app.primaryScreen().devicePixelRatio())
    for scale in (1.0, 1.25, 1.5, 2.0):
        if args.legacy:
            subprocess.run([sys.executable, __file__, "--legacy", args.legacy, "--out", args.out,
                            "--scale", str(scale)], check=True)


if __name__ == "__main__":
    main()
