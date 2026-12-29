from contextlib import closing

from bandori_core.database_manager import DatabaseManager


def test_group_rollover_keeps_other_threads_and_private_messages(tmp_path):
    with closing(DatabaseManager(str(tmp_path / "mixed.db"))) as db:
        def send(kind, text, **extra):
            return db.add_external_chat_message({
                "platform": "qq", "thread_id": "a", "chat_type": kind, "text": text, **extra,
            })

        send("private", "private")
        db.add_external_chat_message({"platform": "other", "thread_id": "a", "text": "other"})
        db._conn.execute("UPDATE external_chat_threads SET updated_at='old' WHERE platform='other'")
        db._conn.commit()
        for i in range(50):
            assert send("group", str(i), unread=i % 2 == 0)["pruned_messages"] == 0
        result = send("group", "50", message_id="latest")
        assert result["pruned_messages"] == 1
        assert result["thread"]["unread_count"] == 26
        assert result["unread"]["total_unread"] == 27
        assert send("group", "50", message_id="latest")["duplicate"]
        assert db._conn.execute(
            "SELECT updated_at FROM external_chat_threads WHERE platform='other'"
        ).fetchone()[0] == "old"
        kept = db._conn.execute(
            "SELECT content FROM external_chat_messages WHERE platform='qq' ORDER BY id"
        )
        assert [row[0] for row in kept] == ["private", *map(str, range(1, 51))]


def test_maintenance_repairs_oversized_legacy_groups_even_without_thread_row(tmp_path):
    with closing(DatabaseManager(str(tmp_path / "legacy.db"))) as db:
        db._conn.executemany(
            "INSERT INTO external_chat_messages(platform,thread_id,chat_type,content) "
            "VALUES(?, 'same', 'group', ?)",
            ((name, str(i)) for name, count in [("a", 60), ("b", 51), ("c", 49)] for i in range(count)),
        )
        db._conn.commit()
        assert db.prune_external_group_chat_limit() == {"deleted_messages": 11}
        assert db.prune_external_group_chat_limit() == {"deleted_messages": 0}
        counts = db._conn.execute("SELECT platform,count(*) FROM external_chat_messages GROUP BY platform")
        assert dict(counts) == {"a": 50, "b": 50, "c": 49}
