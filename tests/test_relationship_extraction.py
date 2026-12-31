import json
from contextlib import closing

from bandori_core.database_manager import DatabaseManager
from bandori_core import _pet_db
from bandori_core.relationship_memory import GLOBAL_MEMORY_CHARACTER, user_key_from_config
from tests.native_llm import agent


def test_extraction_and_context_preserve_user_and_character_scopes(tmp_path):
    with closing(DatabaseManager(str(tmp_path / "memory.db"))) as db:
        db.add_character_memory("A", "alice", "note", "old memory")
        db.add_character_memory("A", "bob", "note", "old memory")
        response = json.dumps({
            "outdated": ["OLDmemory"],
            "memories": [
                {"scope": "user", "content": "shared preference"},
                {"scope": "relationship", "content": "private experience"},
            ],
        })
        extracted = _pet_db.extract_memory(response)
        db.apply_memory_extraction(
            "A", "alice", GLOBAL_MEMORY_CHARACTER, extracted["memories"], extracted["outdated"],
            source_group_message_id=13,
        )

        def context_for(character):
            snapshot = db.get_relationship_context(character, "alice", GLOBAL_MEMORY_CHARACTER)
            return agent("relationship", snapshot, "en_US", "alice")

        context = context_for("A")
        assert "old memory" not in context
        assert "shared preference" in context
        assert "private experience" in context
        other = context_for("B")
        assert "shared preference" in other
        assert "private experience" not in other
        assert db.get_character_memories("A", "alice")[0]["source_group_message_id"] == 13
        assert [row["content"] for row in db.get_character_memories("A", "bob")] == ["old memory"]


def test_settings_and_runtime_use_the_same_user_and_role_keys():
    for cfg, expected in [
        ({}, "__default__"),
        ({"user_name": " Alice "}, "Alice"),
        ({"pov_mode": "role", "pov_role_character": " a ", "user_name": "Bob"}, "__role__:a"),
        ({"active_user_profile": "b", "user_profiles": [{"key": " b "}], "user_name": "Alice"}, "b"),
        ({"active_user_profile": "b", "user_profiles": [{"key": "a"}], "user_name": "Bob"}, "Bob"),
    ]:
        assert user_key_from_config(cfg) == agent("user_key", cfg) == expected


def test_native_memory_result_and_interaction():
    response = json.dumps({
        "relationship": {"trust_delta": "-9", "mood": "unknown"},
        "memories": [{"kind": "profile", "content": "  Alice  Smith  "}, {"content": "Alice Smith"}],
        "outdated": ["Old name", {"content": "OLDNAME"}],
    })
    result = _pet_db.extract_memory(f"prefix {response} suffix")
    assert result["relationship"]["trust_delta"] == -5
    assert result["relationship"]["mood"] == "calm"
    assert result["memories"] == [
        {"kind": "profile", "scope": "user", "content": "Alice Smith", "importance": 60},
    ]
    assert result["outdated"] == ["Old name"]
    assert _pet_db.mood_from_intensity(98) == "happy"
    assert _pet_db.analyze_interaction("谢谢", ["[WINK]"])["trust_delta"] == 3


def test_non_text_model_values_are_not_saved_or_used_for_deletion():
    result = _pet_db.extract_memory(json.dumps({
        "memories": [{"content": True}, {"content": 1.8}, {"content": ["abc"]}],
        "outdated": [True, 1.8, {"content": ["abc"]}],
    }))
    assert result["memories"] == []
    assert result["outdated"] == []
