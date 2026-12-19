"""Compare chat capture trees without rescaling or aligning the candidate."""

import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image


# Stable product elements only. A Slint snapshot should not need to recreate
# Qt's internal viewports, invisible scrollbars, etc. Box lists follow UI order.
LANDMARKS = frozenset(
    """
    ChatWindow GroupSidebar GroupChatListRow GroupListCurrentIndicator NewChatPickerButton
    ChatContent Titlebar TitleAvatar ChatTitle ChatSubtitle MessageArea MessageBubble
    PokeAvatarLabel RoundedPanel FluentContextLabel InputArea SlidingStatusLabel
    Composer ComposerAttachmentCard ChatComposerTextEdit ChatSendButton ChatResizeGrip
    ChatAttachmentDropOverlay ChatAttachmentDropCard ReasoningHeader SearchSourceBadge
    CompactAIWindow compactOutput compactComposer compactInput compactSendButton
    NewChatPickerMenu ChatPickerCheck ChatPickerOpenButton ConversationHistoryMenu
    ConversationHistoryRow GroupChatContextMenu GroupRenameDialog TemporaryBackgroundDialog
    centerWidget TemporaryBackgroundEdit SearchSourcePopup SearchSourceUrl ImagePreviewDialog
""".split()
)


def partial_coverage(rgba):
    """Find intermediate values on a high-contrast edge in a 3x3 neighborhood."""
    pixels = np.pad(rgba, ((1, 1), (1, 1), (0, 0)), mode="edge")
    h, w = rgba.shape[:2]
    low, high = rgba.copy(), rgba.copy()
    for dy in range(3):
        for dx in range(3):
            neighbor = pixels[dy : dy + h, dx : dx + w]
            np.minimum(low, neighbor, out=low)
            np.maximum(high, neighbor, out=high)
    return (high - low >= 32) & (low < rgba) & (rgba < high)


def layout_errors(reference, candidate):
    errors = []
    for key in ("scene", "scale", "theme", "lang", "size"):
        if key not in reference or reference[key] != candidate.get(key):
            errors.append(key)
    boxes = reference.get("controls", {})
    actual = candidate.get("controls", {})
    selected = LANDMARKS.intersection(boxes.keys() | actual.keys())
    if not LANDMARKS.intersection(boxes):
        errors.append("no reference landmarks")
    for name in sorted(selected):
        if not boxes.get(name) or boxes.get(name) != actual.get(name):
            errors.append(name)
    return errors


def compare_image(reference, candidate, diff, *, aa_delta=0, pixels_only=False):
    if not 0 <= aa_delta <= 8:
        raise ValueError("aa_delta must be between 0 and 8")
    errors = []
    with Image.open(reference) as expected, Image.open(candidate) as actual:
        if expected.size != actual.size:
            return dict(passed=False, errors=["image size"], expected=expected.size, actual=actual.size)
        a = np.asarray(expected.convert("RGBA"), dtype=np.int16)
        b = np.asarray(actual.convert("RGBA"), dtype=np.int16)
    if not pixels_only:
        metadata = [
            json.loads(p.with_suffix(".json").read_text(encoding="utf-8")) for p in (reference, candidate)
        ]
        errors.extend(layout_errors(*metadata))
        if metadata[0].get("size") != list(a.shape[1::-1]):
            errors.append("metadata size does not match image")
    delta = np.abs(a - b)
    peak = delta.max(axis=2)
    changed = peak != 0
    accepted = np.zeros_like(changed)
    if aa_delta and changed.any():
        edges = partial_coverage(a) & partial_coverage(b)
        accepted = changed & (peak <= aa_delta) & ((delta == 0) | edges).all(axis=2)
    failed = changed & ~accepted
    if changed.any():
        mask = np.zeros((*peak.shape, 3), dtype=np.uint8)
        mask[accepted] = (255, 194, 0)
        mask[failed] = (250, 0, 66)
        diff.parent.mkdir(exist_ok=True, parents=True)
        Image.fromarray(mask).save(diff)
    return dict(
        passed=not errors and not failed.any(),
        geometry_matches=None if pixels_only else not errors,
        pixels=int(peak.size),
        errors=errors,
        changed=int(changed.sum()),
        rejected=int(failed.sum()),
        edge_candidates=int(accepted.sum()),
        max_delta=int(peak.max()),
    )


def compare(reference, candidate, output, **options):
    for source in (reference, candidate):
        root = source if source.is_dir() else source.parent
        if output.resolve().is_relative_to(root.resolve()) and (
            source.is_dir() or output.resolve() == root.resolve()
        ):
            raise ValueError("Choose a separate output directory")
    if reference.is_file() and candidate.is_file():
        pairs = [(Path(reference.name), reference, candidate)]
    elif reference.is_dir() and candidate.is_dir():
        paths = sorted(p.relative_to(reference) for p in reference.rglob("*.png"))
        pairs = [(name, reference / name, candidate / name) for name in paths]
    else:
        raise ValueError("Two capture directories or two PNGs are required")
    if not pairs:
        raise ValueError("Empty reference set")
    results = {}
    for name, expected, actual in pairs:
        try:
            diff = output / name.with_suffix(".diff.png")
            if diff.resolve() in (expected.resolve(), actual.resolve()):
                raise ValueError("Diff output would overwrite an input")
            result = compare_image(expected, actual, diff, **options)
        except (OSError, ValueError, TypeError, AttributeError) as e:
            result = dict(passed=False, errors=[str(e)])
        results[name.as_posix()] = result
    summary = {
        field: sum(entry.get(field, 0) for entry in results.values())
        for field in ("pixels", "changed", "rejected", "edge_candidates")
    }
    return dict(
        options=options,
        total=len(pairs),
        failed=sum(not entry["passed"] for entry in results.values()),
        compared=sum("pixels" in entry for entry in results.values()),
        geometry_checked=sum(entry.get("geometry_matches") is not None for entry in results.values()),
        geometry_matched=sum(entry.get("geometry_matches") is True for entry in results.values()),
        **summary,
        results=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--output", type=Path, default=Path("test-results/chat-visual/diff"))
    parser.add_argument(
        "--aa-delta",
        type=int,
        choices=range(9),
        default=0,
        help="Allow at most this much channel drift on partially covered edges",
    )
    parser.add_argument("--pixels-only", action="store_true", help="Skip geometry checks for diagnostics")
    args = parser.parse_args()
    try:
        report = compare(
            args.reference, args.candidate, args.output, pixels_only=args.pixels_only, aa_delta=args.aa_delta
        )
    except ValueError as exc:
        parser.error(str(exc))
    args.output.mkdir(exist_ok=True, parents=True)
    (args.output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        f"{report['failed']}/{report['total']} failed, {report['compared']} image pairs compared, "
        f"{report['geometry_matched']}/{report['geometry_checked']} matching layouts, "
        f"{report['changed']}/{report['pixels']} pixels differ, see {args.output / 'report.json'}"
    )
    return int(bool(report["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
