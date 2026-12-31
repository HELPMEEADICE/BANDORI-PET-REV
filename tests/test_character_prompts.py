import json
from pathlib import Path

from bandori_llm import character_prompts as prompts
from bandori_llm.character_prompts import default_character_persona_prompt


def write_catalog(root, key, display, prefix=""):
    (root / f"{prefix}outfit.json").write_text(
        json.dumps({"characters": {key: {"display": display}}}), encoding="utf-8"
    )


def test_read_and_invalidate_only_selected_character(tmp_path, monkeypatch):
    monkeypatch.setattr(prompts, "_BASE_DIR", tmp_path)
    write_catalog(tmp_path, "kasumi", "香澄")
    directory = tmp_path / "characters" / "香澄"
    directory.mkdir(parents=True)
    (directory / "b.md").write_text("B", encoding="utf-8")
    scanned = []
    reads = []
    glob = Path.glob
    read = Path.read_text

    def trace_glob(path, pattern):
        scanned.append((path, pattern))
        return glob(path, pattern)

    def trace_read(path, **kwargs):
        reads.append(path)
        return read(path, **kwargs)

    monkeypatch.setattr(Path, "glob", trace_glob)
    monkeypatch.setattr(Path, "read_text", trace_read)
    assert default_character_persona_prompt("kasumi") == "B"
    reads.clear()
    assert default_character_persona_prompt("kasumi") == "B"
    assert not reads
    assert scanned == [(directory, "*.md")] * 2
    (directory / "a.md").write_text("A", encoding="utf-8")
    assert default_character_persona_prompt("kasumi") == "A\n\nB"
    (directory / "b.md").write_text("Changed", encoding="utf-8")
    assert default_character_persona_prompt("kasumi") == "A\n\nChanged"
    (directory / "a.md").unlink()
    assert default_character_persona_prompt("kasumi") == "Changed"
    write_catalog(tmp_path, "kasumi", "Other")
    assert default_character_persona_prompt("kasumi") == ""


def test_optional_collection_can_appear_and_disappear(tmp_path, monkeypatch):
    monkeypatch.setattr(prompts, "_BASE_DIR", tmp_path)
    write_catalog(tmp_path, "kasumi", "香澄")
    assert prompts.character_markdown("rs_101") == ""
    prefix = "revue_starlight_"
    write_catalog(tmp_path, "rs_101", "華恋", prefix)
    directory = tmp_path / f"{prefix}characters" / "華恋"
    directory.mkdir(parents=True)
    (directory / "a.md").write_text("Profile", encoding="utf-8")
    assert default_character_persona_prompt("rs_101") == "Profile"
    (tmp_path / f"{prefix}outfit.json").unlink()
    assert prompts.character_markdown("rs_101") == ""
