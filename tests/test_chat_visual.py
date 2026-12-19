"""Validate the capture harness without a display, account, or real chat history."""

import json
from pathlib import Path
import sys

from PIL import Image
import pytest

from tools.chat_visual import capture, compare, review


def test_review_uses_local_paths_and_escapes_report_data(tmp_path):
    directory = tmp_path / "report"
    directory.mkdir()
    report = directory / "report.json"
    key = "125-light/messages.png"
    report.write_text(json.dumps({"results": {key: {"errors": ["</script><script>bad"]}}}), encoding="utf-8")
    html = review.generate(tmp_path / "old", tmp_path / "new view", report).read_text(encoding="utf-8")
    assert '"qt": "../old"' in html
    assert '"slint": "../new%20view"' in html
    assert html.count("</script>") == 1
    assert key in html
    report.write_text(json.dumps({"results": {"../outside.png": {}}}), encoding="utf-8")
    with pytest.raises(ValueError):
        review.generate(tmp_path / "old", tmp_path / "new view", report)


@pytest.fixture
def scenes(tmp_path):
    expected = tmp_path / "qt" / "messages.png"
    actual = tmp_path / "slint" / "messages.png"
    for path in (expected, actual):
        path.parent.mkdir()
        scene = Image.new("RGBA", (5, 4), "white")
        # A black/gray/white edge through the center of the synthetic image.
        scene.putpixel((1, 2), (0, 0, 0, 255))
        scene.putpixel((2, 2), (128, 128, 128, 255))
        scene.save(path)
        path.with_suffix(".json").write_text(
            json.dumps(
                {
                    "scene": "messages",
                    "theme": "light",
                    "lang": "zh_CN",
                    "scale": 125,
                    "size": [5, 4],
                    "controls": {"ChatWindow": [[0, 0, 5, 4]], "Titlebar": [[0, 0, 5, 1]]},
                }
            ),
            encoding="utf-8",
        )
    return expected, actual, tmp_path / "diff"


def test_capture_matrix_uses_distinct_isolated_processes(monkeypatch, tmp_path):
    calls = []

    def record(command, *, cwd, env, check):
        assert check and command[1:3] == ["-B", "-I"]
        assert Path(cwd).is_dir() and cwd == env["BANDORI_PET_DATA_DIR"]
        assert env["QT_FONT_DPI"] == "96"
        calls.append((env["QT_SCALE_FACTOR"], command[command.index("--themes") + 1], cwd))

    monkeypatch.setattr(sys, "argv", ["capture", "--output", str(tmp_path)])
    monkeypatch.setattr(capture.subprocess, "run", record)
    capture.main()
    assert {item[:2] for item in calls} == {
        (str(scale), theme) for scale in (1.0, 1.25, 1.5) for theme in ("dark", "light")
    }
    assert len({item[2] for item in calls}) == 6
    assert not any(Path(item[2]).exists() for item in calls)


def test_slint_matrix_coordinates_renderer_scale_and_theme(monkeypatch, tmp_path):
    binary = tmp_path / "capture.exe"
    calls = []

    def record(command, *, cwd, env, check):
        assert check and command[0] == str(binary)
        assert Path(cwd).is_dir() and cwd == env["BANDORI_PET_DATA_DIR"]
        assert env["SLINT_BACKEND"] == "winit-software"
        calls.append((Path(command[1]).name, command[2], env["SLINT_SCALE_FACTOR"]))

    args = ["capture", "--slint", str(binary), "--themes", "dark", "--scales", "125"]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(capture.subprocess, "run", record)
    capture.main()
    assert calls == [("125-dark", "dark", "1.25")]


def test_worker_rejects_external_data_and_network():
    with pytest.raises(RuntimeError, match="Network access"):
        capture.offline("socket.connect", ())
    with pytest.raises(RuntimeError, match="outside the fixture"):
        capture.offline("open", (Path.cwd().parent / "data.db-wal",))
    capture.offline("open", (Path.cwd() / "config.json",))


def test_identical_chat_passes_without_diff(scenes):
    expected, actual, out = scenes
    report = compare.compare(expected.parent, actual.parent, out)
    assert report["failed"] == 0 and report["total"] == 1
    assert report["pixels"] == 20 and report["changed"] == 0
    assert report["geometry_matched"] == report["geometry_checked"] == report["compared"] == 1
    assert not out.exists()


@pytest.mark.parametrize("change", ["missing", "shifted", "extra", "theme", "scale"])
def test_geometry_must_be_identical_even_with_aa_allowance(scenes, change):
    expected, actual, out = scenes
    path = actual.with_suffix(".json")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    if change == "shifted":
        metadata["controls"]["Titlebar"][0][0] = 1
    elif change == "missing":
        del metadata["controls"]["Titlebar"]
    elif change == "extra":
        metadata["controls"]["MessageBubble"] = [[1, 1, 3, 2]]
    else:
        metadata[change] = None
    path.write_text(json.dumps(metadata), encoding="utf-8")
    strict = compare.compare(expected, actual, out, aa_delta=8)
    assert strict["failed"] == strict["geometry_checked"] == 1
    assert strict["changed"] == strict["geometry_matched"] == 0
    diagnostic = compare.compare(expected, actual, out, pixels_only=True)
    assert diagnostic["failed"] == diagnostic["geometry_checked"] == 0


def test_missing_png_and_metadata_fail(scenes):
    expected, actual, out = scenes
    actual.with_suffix(".json").unlink()
    assert compare.compare(expected, actual, out)["failed"] == 1
    actual.unlink()
    assert compare.compare(expected.parent, actual.parent, out)["failed"] == 1


def test_comparison_never_resizes(scenes):
    expected, actual, out = scenes
    Image.new("RGB", (4, 4)).save(actual)
    result = compare.compare(expected, actual, out, pixels_only=True)["results"][expected.name]
    assert not result["passed"] and result["errors"] == ["image size"]


@pytest.mark.parametrize(
    "position, replacement, allowed",
    [
        ((2, 2), (130, 129, 128, 255), True),
        ((2, 2), (131, 128, 128, 255), False),  # drift above the threshold
        ((2, 2), (128, 128, 128, 254), False),  # no partial alpha nearby
        ((1, 2), (1, 0, 0, 255), False),  # solid on one side of the edge
        ((4, 0), (254, 255, 255, 255), False),  # flat fill
    ],
)
def test_only_small_intermediate_edge_drift_is_eligible(scenes, position, replacement, allowed):
    expected, actual, out = scenes
    with Image.open(actual) as source:
        changed = source.copy()
    changed.putpixel(position, replacement)
    changed.save(actual)
    assert compare.compare(expected, actual, out)["failed"] == 1
    result = compare.compare(expected, actual, out, aa_delta=2)["results"][expected.name]
    assert result["passed"] == allowed
    assert result["changed"] == 1 and result["edge_candidates"] == int(allowed)
    with Image.open(out / "messages.diff.png") as mask:
        assert mask.getpixel(position) == ((255, 194, 0) if allowed else (250, 0, 66))


def test_diff_must_be_separate_from_input(scenes):
    expected, actual, _ = scenes
    with pytest.raises(ValueError, match="separate"):
        compare.compare(expected, actual, expected.parent)
    with pytest.raises(ValueError, match="separate"):
        compare.compare(expected.parent, actual.parent, actual.parent / "nested")
