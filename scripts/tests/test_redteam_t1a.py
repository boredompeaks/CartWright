"""Hermetic tests for the redteam_t1a cart-identity probe helpers.

The F4 probes read the boot GET's cart id, but that read is write-free
(PR #381): a fresh identity gets ``id: null`` until a mutation creates the
session cart. These tests drive the helpers with a fake HTTP identity so the
"seed with one refused mutation" fallback is pinned without a live API.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import redteam_t1a


class FakeCookie:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class FakeHttp:
    """One browser identity talking to a fake write-free-read API."""

    def __init__(self, boot_id=None):
        self.cart_id = boot_id
        self.calls = []
        self.jar = [FakeCookie("csrftoken", "token-value")]

    def __iter__(self):
        return iter(self.jar)

    def request(
        self,
        path,
        method="GET",
        body=redteam_t1a.UNSET,
        headers=None,
        content_type="application/json",
    ):
        self.calls.append(
            {"method": method, "path": path, "body": body, "headers": headers or {}}
        )
        if method == "GET":
            return {
                "status": 200,
                "body": json.dumps({"id": self.cart_id}),
                "headers": {},
            }
        # A refused mutation still resolves the identity before rejecting the
        # product, so it creates the session cart the following read reports.
        self.cart_id = 42
        self.jar.append(FakeCookie("sessionid", "seeded-session"))
        return {
            "status": 404,
            "body": json.dumps({"error": "Product not found"}),
            "headers": {},
        }


class CartIdTests(unittest.TestCase):
    def test_write_free_boot_get_is_seeded_with_one_refused_mutation(self):
        jar = FakeHttp()

        self.assertEqual(redteam_t1a.cart_id(jar), 42)

        self.assertEqual([c["method"] for c in jar.calls], ["GET", "POST", "GET"])
        seed = jar.calls[1]
        self.assertEqual(seed["headers"].get("X-CSRFToken"), "token-value")
        self.assertIn("Origin", seed["headers"])

    def test_existing_cart_id_is_used_without_a_mutation(self):
        jar = FakeHttp(boot_id=7)

        self.assertEqual(redteam_t1a.cart_id(jar), 7)

        self.assertEqual([c["method"] for c in jar.calls], ["GET"])


class EnsureSessionTests(unittest.TestCase):
    def test_sessionless_identity_is_seeded_by_a_mutation(self):
        jar = FakeHttp()

        redteam_t1a.ensure_session(jar)

        self.assertIn("POST", [c["method"] for c in jar.calls])
        self.assertTrue(any(c.name == "sessionid" for c in jar.jar))

    def test_existing_session_is_left_alone(self):
        jar = FakeHttp()
        redteam_t1a.ensure_session(jar)
        calls = len(jar.calls)

        redteam_t1a.ensure_session(jar)

        self.assertEqual(len(jar.calls), calls)


if __name__ == "__main__":
    unittest.main()
