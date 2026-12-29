"""Measure ingestion and maintenance in an isolated, already populated database."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.benchmarks.database_benchmark import measure
from bandori_core.database_manager import DatabaseManager


def run(groups, repeats):
    with tempfile.TemporaryDirectory(prefix="external-chat-") as tmp, closing(
        DatabaseManager(str(Path(tmp) / "test.db"))
    ) as db:
        # Give every group a full history without timing fixture creation.
        db._conn.executemany(
            "INSERT INTO external_chat_threads(platform, thread_id, chat_type, unread_count) "
            "VALUES('qq', ?, 'group', 50)", ((str(i),) for i in range(groups)),
        )
        db._conn.executemany(
            "INSERT INTO external_chat_messages(platform, thread_id, chat_type, content) "
            "VALUES('qq', ?, 'group', '消息')", ((str(i),) for i in range(groups) for _ in range(50)),
        )
        db._conn.commit()

        def add():
            result = db.add_external_chat_message(
                {"platform": "qq", "thread_id": "0", "chat_type": "group", "text": "测试消息"}
            )
            assert result["pruned_messages"] == 1 and result["unread"]["total_unread"] == groups * 50

        add()
        insert = measure(add, repeats)
        maintenance = measure(db.prune_external_group_chat_limit, repeats)
        return {"groups": groups, "add": insert, "prune_already_bounded": maintenance}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--groups", type=int, default=100)
    parser.add_argument("--repeats", type=int, default=100)
    options = parser.parse_args()
    if min(options.groups, options.repeats) < 1:
        parser.error("groups and repeats must be positive")
    print(json.dumps(run(options.groups, options.repeats)))
