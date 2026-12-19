"""Offline alpha diagnostics use synthetic pixels and never grant a visual pass."""

import json

import numpy as np
from PIL import Image
import pytest

from tools.chat_visual import alpha_audit, compare


def png(path, colors):
    path.parent.mkdir(exist_ok=True, parents=True)
    image = Image.new("RGBA", (len(colors), 1))
    image.putdata(colors)
    image.save(path)
    return path


def test_enumerate_every_premultiplied_channel():
    # Compare the search-based distance table against exhaustive minimization.
    values = np.arange(256, dtype=np.int32)
    for alpha, distances in enumerate(alpha_audit._DISTANCE):
        levels = np.array([0]) if alpha == 0 else (values[: alpha + 1] * 255 + alpha // 2) // alpha
        expected = np.abs(levels[:, None] - values).min(axis=0)
        np.testing.assert_array_equal(distances, expected)


@pytest.mark.parametrize(
    ("color", "possible"),
    [
        ((0, 0, 0, 0), True),
        ((0, 1, 0, 0), False),
        ((0, 128, 255, 2), True),
        ((0, 127, 255, 2), False),
        ((254, 255, 127, 255), True),
    ],
)
def test_flat_color_has_no_aa_exemption(tmp_path, color, possible):
    original = png(tmp_path / "only.png", [color])
    result = alpha_audit.audit_image(original, aa_delta=8)
    assert result["aa_min_rejected"] == result["unrepresentable"] == int(not possible)
    assert "changed" not in result and "passed" not in result


@pytest.mark.parametrize(
    ("left", "before", "after", "right", "fixed", "lower"),
    [
        # Equal premultiplied values still fail on a flat fill.
        ((128, 2), (127, 2), (128, 2), (128, 2), 1, 1),
        # The adjacent RGB values allow the 127 to 128 rounding on an edge.
        ((0, 2), (127, 2), (128, 2), (255, 2), 0, 0),
        # Only a different alpha can make the unchanged RGB representable.
        ((127, 191), (127, 254), (127, 253), (127, 255), 1, 0),
    ],
)
def test_reference_edge_constraints_and_actual_rejections(tmp_path, left, before, after, right, fixed, lower):
    def rgba(data):
        return [(c, c, c, a) for c, a in data]

    a = png(tmp_path / "a.png", rgba([left, before, right]))
    b = png(tmp_path / "b.png", rgba([left, after, right]))
    result = alpha_audit.audit_image(a, b, aa_delta=2)
    assert result["aa_min_rejected_fixed_alpha"] == fixed
    assert result["aa_min_rejected"] == lower
    strict = compare.compare_image(a, b, tmp_path / "strict.png", pixels_only=True)
    loose = compare.compare_image(a, b, tmp_path / "edges.png", pixels_only=True, aa_delta=2)
    assert strict["rejected"] == 1
    assert result["rejected"] == loose["rejected"] == lower
    if before[1] == after[1]:
        assert result["premultiplied_changed"] == 0
        assert result["rejected_same_premultiplied"] == lower


def test_diagnostics_are_separate_from_capture_and_visual_gate(tmp_path):
    reference, candidate, output = tmp_path / "qt", tmp_path / "slint", tmp_path / "report"
    for key, color in [("100-light", 0), ("150-dark", 253)]:
        png(reference / key / "compact.png", [(color, 0, 0, 255)])
        png(candidate / key / "compact.png", [(255, 0, 0, 255)])
    png(reference / "ignored.png", [(0, 0, 0, 0)])
    output.mkdir()
    (output / "report.json").write_bytes(b"original")
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    alpha_audit.main([str(reference), str(candidate), "--scenes", "compact", "--output", str(output)])
    report = json.loads((output / "alpha-audit.json").read_text(encoding="utf-8"))
    assert report["images"] == 2 and report["diagnostic_only"] is True
    assert report["totals"]["rgba_peak"] == 255
    assert report["totals"]["premultiplied_over_one"] == 2
    assert report["totals"]["aa_min_rejected"] == 0
    assert all(path.read_bytes() == contents for path, contents in originals.items())
    with pytest.raises(SystemExit, match="2"):
        alpha_audit.main([str(reference), "--output", str(reference / "nested")])
    assert not (reference / "nested").exists()


def test_missing_and_mismatched_scenes_are_not_analyzed(tmp_path):
    a = png(tmp_path / "a.png", [(0, 0, 0, 0)])
    b = png(tmp_path / "b.png", [(0, 0, 0, 0), (1, 1, 1, 1)])
    with pytest.raises(ValueError, match="Missing reference scenes"):
        alpha_audit.audit(tmp_path, scenes=["compact"])
    with pytest.raises(ValueError, match="Image size"):
        alpha_audit.audit(a, b)
    with pytest.raises(ValueError, match="aa_delta"):
        alpha_audit.audit(a, b, aa_delta=9)
