"""Regenerate checked-in synthetic cases from an isolated pre-migration tree."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from bandori_services.onebot_message import normalize_onebot_event, onebot_event_mentions_self  # noqa: E402

events = [
    {}, {"text": "already normalized"},
    {"post_type": "notice"}, {"post_type": "meta_event"},
    {"post_type": "message", "content": "  "},
    {"post_type": "message", "content": " hello "},
    {"post_type": "message", "user_id": 12, "self_id": 41, "raw_message": "[CQ:at,qq=411] hey"},
    {"post_type": "message", "self_id": 41, "raw_message": "[CQ:at,other=x,qq=41] hey"},
    {"post_type": "message", "self_id": 41, "raw_message": "[CQ:at,qq=41,other=x] hey"},
    {"post_type": "message", "sender": {"user_id": 1, "nickname": "张"}, "message_seq": 12,
     "raw_message": "hi [CQ:face,x=one][CQ:music]"},
    {"post_type": "message", "target_id": 12, "message": ["plain", " ", "😀"]},
]
for kind in ("text at image record video file face mface emoji reply forward json xml "
             "markdown music dice rps poke share location contact other").split():
    events.append({
        "post_type": "message", "message_type": "group", "group_id": 100, "group_name": "测试组",
        "user_id": 23, "self_id": 42, "sender": {"card": " 甲 ", "nickname": "old"}, "message_id": 31,
        "message": [{"type": kind, "data": {"text": "A", "qq": "42"}}, {"type": "text", "data": {"text": "B"}}],
    })
for who in ({"name": "张三"}, {"qq": "all"}, {}):
    events.append({"post_type": "message", "message": [{"type": "at", "data": who}]})
rows = [
    {"case": i, "event": event, "normalized": normalize_onebot_event(event),
     "mentioned": onebot_event_mentions_self(event)} for i, event in enumerate(events)
]
Path(__file__).with_name("onebot.json").write_text(
    "[\n" + ",\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n]\n", encoding="utf-8",
)
