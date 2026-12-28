from datetime import datetime, timedelta
import unittest

from bandori_core import proactive_care_policy as care

from bandori_core.proactive_care_policy import (
    CARE_DESKTOP_STATES,
    evaluate_proactive_care,
    mark_proactive_care_result,
    normalize_proactive_care_policy,
)


class ProactiveCarePolicyTest(unittest.TestCase):
    def test_quiet_hours_and_bypass_across_states(self):
        now = datetime(2026, 6, 9, 23, 59, 45, 1234)

        policy = normalize_proactive_care_policy({
            "global_cooldown_minutes": "35",
            "state_rules": {
                "gaming": {"mode": " Silent ", "allow_lifestyle_reminders": 0},
                "web": {"cooldown_multiplier": "nan", "allow_screen_awareness": "no"},
                "unknown": None,
            },
        })
        policy = mark_proactive_care_result(policy, kind="screen_awareness", now=now)
        skipped = mark_proactive_care_result(policy, kind="other", skip_reason="🙃" * 200)
        self.assertEqual(skipped["last_skip_reason"], "🙃" * 160)
        for state in CARE_DESKTOP_STATES:
            desktop = {"state": state}
            for quiet in (True, False):
                policy["quiet_hours_enabled"] = quiet
                ready = care.screen_eligible_at(policy, now, desktop, now)
                if quiet:
                    self.assertEqual(ready, datetime(2026, 6, 10, 8, 1))
                else:
                    self.assertGreaterEqual(ready, now + timedelta(minutes=35))
                for kind in ("screen_awareness", "proactive_companion"):
                    for subkind in ("water", "bedtime"):
                        for bypass in (True, False):
                            result = evaluate_proactive_care(
                                policy, kind=kind, proactive_kind=subkind,
                                desktop_state=desktop, now=now, bypass=bypass,
                            )
                            blocked = (state == "gaming" and (kind == "screen_awareness" or subkind == "water"))
                            blocked |= state == "web" and kind == "screen_awareness"
                            self.assertEqual(result["allow"], bypass and not quiet and not blocked)
                            if quiet:
                                self.assertEqual(result["reason"], "quiet_hours")

    def test_global_cooldown_tolerates_infinite_config_value(self):
        policy = normalize_proactive_care_policy({
            "global_cooldown_minutes": float("inf"),
        })

        self.assertEqual(30, policy["global_cooldown_minutes"])

    def test_default_policy_has_all_state_rules(self):
        policy = normalize_proactive_care_policy({})

        self.assertTrue(policy["enabled"])
        self.assertEqual(30, policy["global_cooldown_minutes"])
        self.assertEqual(set(CARE_DESKTOP_STATES), set(policy["state_rules"]))

    def test_quiet_hours_wrap_midnight(self):
        policy = normalize_proactive_care_policy({
            "quiet_hours_enabled": True,
            "quiet_start": "23:30",
            "quiet_end": "08:00",
        })

        decision = evaluate_proactive_care(
            policy,
            kind="proactive_companion",
            proactive_kind="water",
            desktop_state={"state": "web"},
            now=datetime(2026, 6, 9, 0, 30, 0),
        )

        self.assertFalse(decision["allow"])
        self.assertEqual("quiet_hours", decision["reason"])

    def test_gaming_media_and_chatting_allow_lifestyle_by_default(self):
        for state in ("gaming", "media", "chatting"):
            with self.subTest(state=state):
                decision = evaluate_proactive_care(
                    {},
                    kind="proactive_companion",
                    proactive_kind="water",
                    desktop_state={"state": state},
                    now=datetime(2026, 6, 9, 12, 0, 0),
                )
                self.assertTrue(decision["allow"])

    def test_idle_allows_after_cooldown(self):
        now = datetime(2026, 6, 9, 12, 0, 0)
        policy = mark_proactive_care_result({}, kind="proactive_companion", now=now - timedelta(hours=1))

        decision = evaluate_proactive_care(
            policy,
            kind="proactive_companion",
            proactive_kind="water",
            desktop_state={"state": "idle"},
            now=now,
        )

        self.assertTrue(decision["allow"])

    def test_coding_uses_cooldown_multiplier(self):
        now = datetime(2026, 6, 9, 12, 0, 0)
        policy = mark_proactive_care_result({}, kind="proactive_companion", now=now - timedelta(minutes=40))

        decision = evaluate_proactive_care(
            policy,
            kind="proactive_companion",
            proactive_kind="water",
            desktop_state={"state": "coding"},
            now=now,
        )

        self.assertFalse(decision["allow"])
        self.assertEqual("cooldown", decision["reason"])

    def test_legacy_screen_awareness_bypass_is_ignored(self):
        policy = normalize_proactive_care_policy({
            "screen_awareness_respect_policy": False,
            "quiet_hours_enabled": True,
            "quiet_start": "00:00",
            "quiet_end": "23:59",
        })

        decision = evaluate_proactive_care(
            policy,
            kind="screen_awareness",
            desktop_state={"state": "gaming"},
            now=datetime(2026, 6, 9, 12, 0, 0),
        )

        self.assertFalse(decision["allow"])
        self.assertEqual("quiet_hours", decision["reason"])
        self.assertNotIn("screen_awareness_respect_policy", policy)


if __name__ == "__main__":
    unittest.main()
