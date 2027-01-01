import json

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
    # The underlying cache hit is checked by Arc::ptr_eq in the Rust
    # persona_cache_is_versioned_and_cannot_escape_the_catalog test.
    store = prompts._store(tmp_path)
    assert default_character_persona_prompt("kasumi") == "B"
    assert default_character_persona_prompt("kasumi") == "B"
    assert prompts._store(tmp_path) is store
    (directory / "a.md").write_text("A", encoding="utf-8")
    assert default_character_persona_prompt("kasumi") == "A\n\nB"
    (directory / "b.md").write_text("Changed", encoding="utf-8")
    assert default_character_persona_prompt("kasumi") == "A\n\nChanged"
    (directory / "a.md").unlink()
    assert default_character_persona_prompt("kasumi") == "Changed"
    write_catalog(tmp_path, "kasumi", "Other")
    assert default_character_persona_prompt("kasumi") == ""
    write_catalog(tmp_path, "custom", "原创角色")
    assert "角色名：原创角色" in default_character_persona_prompt("custom")


def test_optional_collection_can_appear_and_disappear(tmp_path, monkeypatch):
    monkeypatch.setattr(prompts, "_BASE_DIR", tmp_path)
    write_catalog(tmp_path, "kasumi", "香澄")
    assert prompts._store(tmp_path).markdown("rs_101") == ""
    prefix = "revue_starlight_"
    write_catalog(tmp_path, "rs_101", "華恋", prefix)
    directory = tmp_path / f"{prefix}characters" / "華恋"
    directory.mkdir(parents=True)
    (directory / "a.md").write_text("Profile", encoding="utf-8")
    assert default_character_persona_prompt("rs_101") == "Profile"
    (tmp_path / f"{prefix}outfit.json").unlink()
    assert prompts._store(tmp_path).markdown("rs_101") == ""
