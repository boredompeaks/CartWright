"""The secret scanner's rule sees every staff API key format."""

import re
import tomllib

from django.conf import settings
from django.test import SimpleTestCase


class ApiKeyScanningRuleTests(SimpleTestCase):
    def test_every_key_format_is_the_whole_finding(self):
        config = tomllib.loads(
            (settings.BASE_DIR.parent / ".gitleaks.toml").read_text("utf-8")
        )
        (rule,) = [r for r in config["rules"] if r["id"] == "cartwright-staff-api-key"]
        pattern = re.compile(rule["regex"])
        # gitleaks takes a capture group, not the match, as the secret, and then
        # allowlists a short word like "k" away.
        self.assertEqual(pattern.groups, 0)
        for marker in ("cwk_", "cw_live_", "cw_test_"):
            with self.subTest(marker):
                self.assertIsNotNone(pattern.fullmatch(marker + "a1_-" * 10 + "Zz9"))
