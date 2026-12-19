r"""Measure limits of Slint software snapshots without changing visual acceptance.

Run from the project root with a reference PNG or capture tree. An optional
second PNG or tree adds measurements for an actual rendering. For example,

    python tools/chat_visual/alpha_audit.py test-results/chat-visual/qt \
        test-results/chat-visual/slint --scenes compact passive ephemeral \
        --aa-delta 2 --output test-results/chat-visual/alpha

In i-slint-renderer-software 1.18.1, SoftwareRenderer::take_snapshot converts
each 8-bit premultiplied channel p at alpha a to straight RGBA. For a > 0 the
output is floor((255*p + floor(a/2)) / a), where 0 <= p <= a. Zero alpha
produces transparent black. This leaves gaps. At alpha 2 the only possible
channel values are 0, 128 and 255. A reference value of 127 is unreachable.

unrepresentable counts reference pixels with any such gap at the given alpha.
aa_min_rejected is a lower bound even if the renderer could choose any legal
premultiplied color and alpha independently at each pixel. Only intermediate
channels on high-contrast reference edges may change. The candidate must
also have eligible edges in compare.py. Ignoring that second constraint can
only underestimate rejections. aa_min_rejected_fixed_alpha keeps alpha exact.

Optional pair measurements reconstruct 8-bit premultiplied RGB by rounding
channel * alpha / 255, leaving alpha unchanged. Equality after this lossy
conversion can explain discrepancies. It cannot replace the strict straight
RGBA and geometry checks in compare.py. This tool never awards a pass, edits
an image, writes a diff, or changes an acceptance report.
"""

import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image

if __package__:
    from .compare import partial_coverage
else:
    from compare import partial_coverage


def _channel_distances():
    """Minimum distance to an attainable straight value, indexed by alpha and value."""
    values = np.arange(256, dtype=np.int32)
    distance = np.empty((256, 256), dtype=np.int16)
    distance[0] = values
    for alpha in range(1, 256):
        legal = (255 * values[: alpha + 1] + alpha // 2) // alpha
        right = np.searchsorted(legal, values)
        left = np.maximum(right - 1, 0)
        distance[alpha] = np.minimum(values - legal[left], legal[right] - values)
    return distance


_DISTANCE = _channel_distances()


def _gaps(rgba):
    return (_DISTANCE[rgba[..., 3:], rgba[..., :3]] > 0).any(axis=2)


def _bounds(reference, coverage, aa_delta):
    gaps = _gaps(reference)
    count = int(np.count_nonzero(gaps))
    if not count or not aa_delta:
        return count, count, count
    # At all other pixels the reference itself is an attainable choice.
    pixels = reference[gaps].astype(np.int16)
    allowance = coverage[gaps].astype(np.int16) * aa_delta

    def feasible(offset):
        alpha = pixels[:, 3:] + offset
        valid = (alpha >= 0) & (alpha <= 255) & (abs(offset) <= allowance[:, 3:])
        distance = _DISTANCE[alpha.clip(0, 255), pixels[:, :3]]
        return valid[:, 0] & (distance <= allowance[:, :3]).all(axis=1)

    possible = feasible(0)
    fixed = int(np.count_nonzero(~possible))
    for step in range(1, aa_delta + 1):
        possible |= feasible(-step) | feasible(step)
    return count, fixed, int(np.count_nonzero(~possible))


def _premultiplied(rgba):
    pixels = rgba.astype(np.int32)
    pixels[..., :3] = (pixels[..., :3] * pixels[..., 3:] + 127) // 255
    return pixels


def _read(path):
    with Image.open(path) as image:
        return np.asarray(image.convert("RGBA"), dtype=np.uint8)


def audit_image(reference, candidate=None, *, aa_delta=0):
    if not 0 <= aa_delta <= 8:
        raise ValueError("aa_delta must be between 0 and 8")
    expected = _read(reference)
    coverage = partial_coverage(expected) if aa_delta else None
    gaps, fixed, lower = _bounds(expected, coverage, aa_delta)
    result = dict(
        pixels=int(expected.shape[0] * expected.shape[1]),
        unrepresentable=gaps,
        aa_min_rejected_fixed_alpha=fixed,
        aa_min_rejected=lower,
    )
    if candidate is None:
        return result

    actual = _read(candidate)
    if actual.shape != expected.shape:
        raise ValueError(f"Image size mismatch: {reference} and {candidate}")
    delta = np.abs(expected.astype(np.int16) - actual)
    peak = delta.max(axis=2)
    changed = peak != 0
    rejected = changed
    if aa_delta:
        edges = coverage & partial_coverage(actual)
        rejected = changed & ((peak > aa_delta) | ((delta != 0) & ~edges).any(axis=2))
    premul = np.abs(_premultiplied(expected) - _premultiplied(actual)).max(axis=2)
    result.update(
        candidate_unrepresentable=int(_gaps(actual).sum()),
        changed=int(changed.sum()),
        rejected=int(rejected.sum()),
        rgba_peak=int(peak.max()),
        premultiplied_changed=int(np.count_nonzero(premul)),
        premultiplied_over_one=int((premul > 1).sum()),
        premultiplied_peak=int(premul.max()),
        rejected_same_premultiplied=int((rejected & (premul == 0)).sum()),
    )
    return result


def audit(reference, candidate=None, *, scenes=None, aa_delta=0):
    if candidate is not None and reference.is_dir() != candidate.is_dir():
        raise ValueError("Use two PNG files or two capture directories")
    if reference.is_dir():
        paths = sorted(reference.rglob("*.png"))
    else:
        paths = [reference]
    if scenes:
        missing = set(scenes) - {path.stem for path in paths}
        if missing:
            raise ValueError(f"Missing reference scenes: {sorted(missing)}")
        paths = [path for path in paths if path.stem in scenes]
    if not paths:
        raise ValueError("Empty reference set")

    results = {}
    for path in paths:
        name = path.relative_to(reference) if reference.is_dir() else Path(path.name)
        other = candidate / name if candidate is not None and candidate.is_dir() else candidate
        results[name.as_posix()] = audit_image(path, other, aa_delta=aa_delta)
    totals = {}
    for key in next(iter(results.values())):
        aggregate = max if key.endswith("_peak") else sum
        totals[key] = aggregate(row[key] for row in results.values())
    return dict(
        diagnostic_only=True,
        renderer="i-slint-renderer-software 1.18.1",
        aa_delta=aa_delta,
        images=len(results),
        totals=totals,
        results=results,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reference", type=Path, help="Reference PNG or capture directory")
    parser.add_argument("candidate", nargs="?", type=Path, help="Optional candidate PNG or capture directory")
    parser.add_argument("--scenes", nargs="+", help="Restrict by PNG stem across all scales and themes")
    parser.add_argument("--aa-delta", type=int, choices=range(9), default=0)
    parser.add_argument("--output", type=Path, help="Directory for alpha-audit.json (default stdout)")
    args = parser.parse_args(argv)
    try:
        if args.output:
            target = args.output / "alpha-audit.json"
            for source in (args.reference, args.candidate):
                if source is None:
                    continue
                root = source if source.is_dir() else source.parent
                if target.resolve().parent == root.resolve() or target.resolve().is_relative_to(source.resolve()):
                    raise ValueError("Choose an output directory outside the captures")
        report = audit(args.reference, args.candidate, scenes=args.scenes, aa_delta=args.aa_delta)
        if args.output:
            args.output.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(f"Diagnostic only. {report['images']} images. See {target}")
        else:
            print(json.dumps(report, indent=2))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
