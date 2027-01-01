import unittest

from bandori_core.proactive_care_policy import (
    CARE_DESKTOP_STATES,
    normalize_proactive_care_policy,
)


class ProactiveCarePolicyTest(unittest.TestCase):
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

    def test_settings_normalize_rules_and_drop_legacy_bypass(self):
        policy = normalize_proactive_care_policy({
            "screen_awareness_respect_policy": False,
            "state_rules": {"gaming": {"mode": " Silent "}, "web": {"cooldown_multiplier": "nan"}},
            "last_skip_reason": "🙃" * 200,
        })
        self.assertNotIn("screen_awareness_respect_policy", policy)
        self.assertEqual(policy["last_skip_reason"], "🙃" * 160)
        self.assertEqual(policy["state_rules"]["gaming"]["mode"], "silent")
        self.assertEqual(policy["state_rules"]["web"]["cooldown_multiplier"], 4.0)
