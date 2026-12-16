import json
from contextlib import closing

from bandori_core.database_manager import DatabaseManager
from bandori_core.relationship_memory import build_relationship_context, store_extracted_memories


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
        store_extracted_memories(db, "A", "alice", response, source_group_message_id=13)
        context = build_relationship_context(db, "A", "alice")
        assert "old memory" not in context
        assert "shared preference" in context
        assert "private experience" in context
        other = build_relationship_context(db, "B", "alice")
        assert "shared preference" in other
        assert "private experience" not in other
        assert db.get_character_memories("A", "alice")[0]["source_group_message_id"] == 13
        assert [row["content"] for row in db.get_character_memories("A", "bob")] == ["old memory"]


def test_native_memory_result_and_interaction():
    from bandori_core.relationship_memory import analyze_interaction, mood_from_intensity, parse_memory_result

    response = json.dumps({
        "relationship": {"trust_delta": "-9", "mood": "unknown"},
        "memories": [{"kind": "profile", "content": "  Alice  Smith  "}, {"content": "Alice Smith"}],
        "outdated": ["Old name", {"content": "OLDNAME"}],
    })
    result = parse_memory_result(f"prefix {response} suffix")
    assert result["relationship"]["trust_delta"] == -5
    assert result["relationship"]["mood"] == "calm"
    assert result["memories"] == [
        {"kind": "profile", "scope": "user", "content": "Alice Smith", "importance": 60},
    ]
    assert result["outdated"] == ["Old name"]
    assert mood_from_intensity(98) == "happy"
    assert analyze_interaction("谢谢", ["[WINK]"])["trust_delta"] == 3


def test_non_text_model_values_are_not_saved_or_used_for_deletion():
    from bandori_core.relationship_memory import parse_memory_result

    result = parse_memory_result(json.dumps({
        "memories": [{"content": True}, {"content": 1.8}, {"content": ["abc"]}],
        "outdated": [True, 1.8, {"content": ["abc"]}],
    }))
    assert result["memories"] == []
    assert result["outdated"] == []
