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
