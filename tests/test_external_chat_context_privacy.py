import pytest

from bandori_core.database_manager import DatabaseManager


@pytest.fixture
def database(tmp_path):
    db = DatabaseManager(str(tmp_path / "chat.db"))
    events = [
        ("qq", "shared", "private", "PRIVATE_SAME_ID_SECRET"),
        ("qq", "shared", "", "LEGACY_UNSCOPED_SECRET"),
        ("qq", "shared", "group", "CURRENT_GROUP_MESSAGE"),
        ("qq", "other-group", "group", "OTHER_GROUP_SECRET"),
        ("qq", "private-friend", "private", "PRIVATE_FRIEND_SECRET"),
        ("discord", "shared", "group", "OTHER_PLATFORM_SECRET"),
    ]
    for platform, thread_id, chat_type, text in events:
        db.add_external_chat_message({
            "platform": platform, "thread_id": thread_id, "chat_type": chat_type,
            "text": text, "sender_name": "sender",
        })
    try:
        yield db
    finally:
        db.close()


def test_group_context_excludes_other_threads_platforms_and_private_id_collisions(database):
    context = database.external_chat_context_text(platform="qq", thread_id="shared", chat_type="group")

    assert "CURRENT_GROUP_MESSAGE" in context
    assert "SECRET" not in context


def test_private_context_is_scoped_to_the_current_friend(database):
    context = database.external_chat_context_text(
        platform="qq", thread_id="private-friend", chat_type="private",
    )

    assert "PRIVATE_FRIEND_SECRET" in context
    for text in ("PRIVATE_SAME_ID_SECRET", "OTHER_GROUP_SECRET", "OTHER_PLATFORM_SECRET", "CURRENT_GROUP_MESSAGE"):
        assert text not in context


@pytest.mark.parametrize("scope", [
    {"platform": "qq"},
    {"platform": "qq", "thread_id": "shared"},
    {"platform": "", "thread_id": "shared", "chat_type": "group"},
    {"platform": "qq", "thread_id": "", "chat_type": "group"},
    {"platform": "qq", "thread_id": "shared", "chat_type": "invalid"},
    {"platform": "qq", "thread_id": "missing", "chat_type": "group"},
    {"platform": "qq", "thread_id": "shared", "chat_type": "private"},
])
def test_missing_or_incomplete_scope_never_returns_aggregate_context(database, scope):
    assert database.external_chat_context_text(**scope) == ""


def test_desktop_aggregate_context_remains_available(database):
    context = database.external_chat_context_text(limit_threads=12)

    assert "PRIVATE_FRIEND_SECRET" in context
    assert "OTHER_GROUP_SECRET" in context
    assert "OTHER_PLATFORM_SECRET" in context
