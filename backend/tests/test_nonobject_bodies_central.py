"""#72 central guard: ObjectJSONParser gives every write endpoint the
non-object-body protection per-endpoint ``_object_body`` guards encode,
without touching any view. The regression pin is a synthetic unguarded
hand-parsed endpoint (``request.data.get`` with no isinstance guard): on
the base tree a non-object body raises AttributeError there; with the
guard it answers the endpoint's own missing-field 400.
"""

import io
from types import SimpleNamespace

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings, tag
from django.urls import path
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ParseError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from common.parsers import ObjectJSONParser
from common.testing import ApiTestCase
from products.models import Product

RAW_BODIES = ("[]", "[1,2]", "42", '"hello"', "null", "true")


@api_view(["POST"])
@permission_classes([AllowAny])
def _unguarded_write(request):
    """A new hand-parsed endpoint with no body guard of its own."""
    name = request.data.get("name")
    if not name:
        return Response({"error": "name is required"}, status=400)
    return Response({"name": name}, status=201)


urlpatterns = [path("probe-unguarded/", _unguarded_write)]


@tag("products")
class CentralGuardUnguardedEndpointTests(ApiTestCase):
    def test_non_object_bodies_are_400_never_500_on_unguarded_write(self):
        self.client.raise_request_exception = False
        with override_settings(ROOT_URLCONF=__name__):
            for body in RAW_BODIES:
                with self.subTest(body=body):
                    cache.clear()
                    res = self.client.post(
                        "/probe-unguarded/", body, content_type="application/json"
                    )
                    self.assertEqual(res.status_code, 400, res.data)
                    self.assertEqual(res.data["code"], "validation_error")
                    self.assertEqual(res.data["error"], "name is required")

    def test_valid_object_body_flow_is_untouched(self):
        with override_settings(ROOT_URLCONF=__name__):
            res = self.client.post(
                "/probe-unguarded/", '{"name": "x"}', content_type="application/json"
            )
            self.assertEqual(res.status_code, 201, res.data)


@tag("products")
class CentralGuardSerializerShapeTests(ApiTestCase):
    """Serializer-fed writes keep DRF shape validation: a non-object body
    is a 400, never a valid empty (partial) update."""

    def setUp(self):
        self.staff = self.make_staff("centralstaff")
        self.client.force_authenticate(self.staff)
        self.product = self.make_product(stock=5)

    def test_create_non_objects_are_400_envelope(self):
        for body in RAW_BODIES:
            with self.subTest(body=body):
                cache.clear()
                res = self.client.post(
                    "/api/v1/store/products/", body, content_type="application/json"
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["code"], "validation_error")
        self.assertEqual(Product.objects.count(), 1)

    def test_patch_non_objects_are_400_and_write_no_audit(self):
        from django.contrib.admin.models import LogEntry

        before = LogEntry.objects.count()
        for body in RAW_BODIES:
            with self.subTest(body=body):
                cache.clear()
                res = self.client.patch(
                    f"/api/v1/store/products/{self.product.slug}/",
                    body,
                    content_type="application/json",
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["code"], "validation_error")
        self.assertEqual(LogEntry.objects.count(), before)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)

    def test_valid_object_flow_is_untouched(self):
        payload = {
            "name": "Central Guard Cartwright",
            "description": "desc",
            "category": "Floral",
            "variants": [{"name": "30 ml", "price": "10.00", "stock": 1}],
        }
        res = self.client.post("/api/v1/store/products/", payload, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["slug"], "central-guard-cartwright")
        self.assertEqual(res.data["stock"], 1)
        self.assertEqual(res.data["price"], "10.00")


@tag("products")
class CentralGuardBlindProbesTests(ApiTestCase):
    def setUp(self):
        self.staff = self.make_staff("probestaff2")
        self.client.force_authenticate(self.staff)
        self.product = self.make_product(stock=5)

    def test_empty_body_matches_empty_object(self):
        cache.clear()
        empty = self.client.post(
            "/api/v1/store/products/", "", content_type="application/json"
        )
        cache.clear()
        obj = self.client.post(
            "/api/v1/store/products/", "{}", content_type="application/json"
        )
        self.assertEqual(empty.status_code, 400, empty.data)
        self.assertEqual(empty.content, obj.content)

    def test_invalid_json_handling_unchanged(self):
        res = self.client.post(
            "/api/v1/store/products/", "{bad json", content_type="application/json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["code"], "validation_error")
        self.assertIn("JSON parse error", res.data["error"])

    def test_get_with_body_unaffected(self):
        res = self.client.generic(
            "GET", "/api/v1/store/products/", data="[]", content_type="application/json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 1)

    def test_form_post_unaffected(self):
        # FormParser is untouched by the JSON guard: a form post with no
        # fields reaches the same serializer field-error 400 as before.
        cache.clear()
        product = self.make_product()
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/", {"name": ""}, format="multipart"
        )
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
            f"/api/v1/account/addresses/{addr.pk}/",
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

    def test_write_non_objects_become_empty_get_safe_placeholder(self):
        from collections.abc import Mapping

        for body in RAW_BODIES:
            with self.subTest(body=body):
                parsed = self._parse(body)
                self.assertIsNone(parsed.get("name"))
                self.assertFalse(parsed)
                self.assertNotIsInstance(parsed, dict)
                self.assertNotIsInstance(parsed, Mapping)

    def test_write_object_passes_through(self):
        parsed = self._parse('{"a": 1}')
        self.assertEqual(parsed, {"a": 1})
        self.assertIs(type(parsed), dict)

    def test_safe_methods_keep_parsed_value(self):
        for method in ("GET", "DELETE", "HEAD", "OPTIONS"):
            with self.subTest(method=method):
                self.assertEqual(self._parse("[1,2]", method), [1, 2])

    def test_invalid_json_still_raises_parse_error(self):
        with self.assertRaises(ParseError):
            self._parse("{bad json")
