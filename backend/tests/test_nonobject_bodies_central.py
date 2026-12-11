"""#72 central guard: ObjectJSONParser gives every write endpoint the
non-object-body rule per-endpoint ``_object_body`` guards encode, without
touching any view. The regression pin is a previously-unguarded write
(staff product create, serializer-fed, no ``_object_body``): on the base
tree a non-object body answers DRF's serializer ``non_field_errors`` 400,
not the empty-object 400; with the guard it is byte-identical to ``{}``.
"""

import io
from types import SimpleNamespace

from django.core.cache import cache
from django.test import SimpleTestCase, tag
from rest_framework.exceptions import ParseError

from common.parsers import ObjectJSONParser
from common.testing import ApiTestCase
from products.models import products

RAW_BODIES = ("[]", "[1,2]", "42", '"hello"', "null", "true")


@tag("products")
class CentralGuardUnguardedEndpointTests(ApiTestCase):
    URL = "/api/products/"

    def setUp(self):
        self.staff = self.make_staff("centralstaff")
        self.client.force_authenticate(self.staff)

    def _post_raw(self, body):
        cache.clear()
        return self.client.post(self.URL, body, content_type="application/json")

    def test_non_object_bodies_match_empty_object_on_unguarded_write(self):
        expected = self._post_raw("{}")
        self.assertEqual(expected.status_code, 400, expected.data)
        self.assertEqual(expected.data["code"], "validation_error")
        for body in RAW_BODIES:
            with self.subTest(body=body):
                res = self._post_raw(body)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["code"], "validation_error")
                self.assertEqual(res.content, expected.content)
                self.assertEqual(res.data, expected.data)
        self.assertEqual(products.objects.count(), 0)

    def test_valid_object_body_flow_is_untouched(self):
        payload = {
            "name": "Central Guard Cartwright",
            "description": "desc",
            "price": "10.00",
            "size": 30,
            "stock": 1,
            "category": "Floral",
        }
        res = self.client.post(self.URL, payload, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["slug"], "central-guard-cartwright")


@tag("products")
class CentralGuardBlindProbesTests(ApiTestCase):
    def setUp(self):
        self.staff = self.make_staff("probestaff2")
        self.client.force_authenticate(self.staff)
        self.product = self.make_product(stock=5)

    def test_empty_body_matches_empty_object(self):
        cache.clear()
        empty = self.client.post("/api/products/", "", content_type="application/json")
        cache.clear()
        obj = self.client.post("/api/products/", "{}", content_type="application/json")
        self.assertEqual(empty.status_code, 400, empty.data)
        self.assertEqual(empty.content, obj.content)

    def test_invalid_json_handling_unchanged(self):
        res = self.client.post(
            "/api/products/", "{bad json", content_type="application/json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["code"], "validation_error")
        self.assertIn("JSON parse error", res.data["error"])

    def test_get_with_body_unaffected(self):
        res = self.client.generic(
            "GET", "/api/products/", data="[]", content_type="application/json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 1)

    def test_form_post_unaffected(self):
        # FormParser is untouched by the JSON guard: a form post with no
        # fields reaches the same serializer field-error 400 as before.
        cache.clear()
        res = self.client.post("/api/products/", {"name": ""})
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["code"], "validation_error")
        self.assertIn("name", res.data["details"])

    def test_delete_with_non_object_body_unaffected(self):
        user = self.make_user("deluser")
        client = self.fresh_client()
        client.force_authenticate(user)
        addr = user.addresses.create(
            line1="1 Rose Lane", city="Mumbai", postal_code="400001"
        )
        res = client.delete(
            f"/api/accounts/addresses/{addr.pk}/",
            "[]",
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 204, getattr(res, "content", b""))


@tag("products")
class ObjectJSONParserUnitTests(SimpleTestCase):
    def _parse(self, body, method="POST"):
        parser = ObjectJSONParser()
        ctx = {"request": SimpleNamespace(method=method)}
        return parser.parse(io.BytesIO(body.encode()), "application/json", ctx)

    def test_write_non_objects_coerce_to_empty_object(self):
        for body in RAW_BODIES:
            with self.subTest(body=body):
                self.assertEqual(self._parse(body), {})

    def test_write_object_passes_through(self):
        parsed = self._parse('{"a": 1}')
        self.assertEqual(parsed, {"a": 1})
        self.assertIs(type(parsed), dict)

    def test_coerced_body_is_not_a_plain_dict(self):
        # RefreshView merges the cookie only into a plain-dict body; a
        # coerced non-object must not become a presented object there.
        parsed = self._parse("[1,2]")
        self.assertEqual(parsed, {})
        self.assertIsNot(type(parsed), dict)

    def test_safe_methods_keep_parsed_value(self):
        for method in ("GET", "DELETE", "HEAD", "OPTIONS"):
            with self.subTest(method=method):
                self.assertEqual(self._parse("[1,2]", method), [1, 2])

    def test_invalid_json_still_raises_parse_error(self):
        with self.assertRaises(ParseError):
            self._parse("{bad json")
