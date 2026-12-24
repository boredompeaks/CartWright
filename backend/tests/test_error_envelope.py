import json
from types import SimpleNamespace
from unittest.mock import patch

from django.http import HttpResponse
from django.test import override_settings
from django.urls import path
from rest_framework.exceptions import APIException

from common import errors as common_errors
from common.errors import (
    ErrorEnvelopeMiddleware,
    NonEnvelopeErrorResponse,
    error_envelope_exception_handler,
)
from common.testing import ApiTestCase
from ops import views as ops_views


def _broken_json_view(request):
    return HttpResponse("{broken", status=400, content_type="application/json")


def _boom_view(request):
    raise RuntimeError("secret-traceback-marker")


urlpatterns = [
    path("broken-json/", _broken_json_view),
    path("boom71/", _boom_view),
]


class ErrorEnvelopeTests(ApiTestCase):
    def test_adhoc_error_body_is_enveloped(self):
        self.make_product()
        res = self.client.get("/api/v1/store/products/does-not-exist/")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(
            res.data,
            {
                "error": "Product not found",
                "code": "not_found",
                "details": {},
            },
        )

    def test_drf_permission_denial_is_enveloped(self):
        res = self.client.post("/api/v1/store/products/", {"name": "X"}, format="json")
        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual(
            res.data,
            {
                "error": "Administrator access is required.",
                "code": "permission_denied",
                "details": {},
            },
        )

    def test_drf_authentication_error_is_enveloped(self):
        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 401, res.data)
        self.assertEqual(res.data["code"], "not_authenticated")
        self.assertIsInstance(res.data["error"], str)
        self.assertEqual(res.data["details"], {})

    def test_serializer_field_errors_move_into_details(self):
        res = self.client.post(
            "/api/v1/account/register/", {"username": "enveloper"}, format="json"
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["code"], "validation_error")
        self.assertEqual(res.data["error"], "Validation failed.")
        self.assertIsInstance(res.data["details"]["password"], list)

    def test_scalar_context_moves_into_details(self):
        product = self.make_product(price="100.00", stock=5)
        self.register_and_verify()
        self.api_login()
        self.seed_session_cart([(product, 1)])
        self.make_coupon(code="BIGSPEND", minimum_order_amount="5000")
        res = self.checkout(coupon_code="BIGSPEND")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Minimum order amount is required")
        # The context moves into details; the money value stays a 2-dp string so the envelope never hands the client a JSON float.
        self.assertEqual(res.data["details"]["minimum_order_amount"], "5000.00")

    def test_non_error_json_body_is_untouched(self):
        # Load is judged from the whole process, so earlier tests would leak in.
        with (
            patch.object(ops_views, "get_health", return_value={"status": "degraded"}),
            patch.object(ops_views.pressure, "current", return_value={"state": "ok"}),
        ):
            res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.content)
        self.assertEqual(json.loads(res.content), {"status": "degraded", "load": "ok"})
        self.assertNotIn(b"code", res.content)

    def test_error_json_body_on_plain_view_is_rewritten(self):
        with patch.object(
            ops_views,
            "get_health",
            return_value={"status": "degraded", "error": "boom"},
        ):
            res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.content)
        body = json.loads(res.content)
        self.assertEqual(body["error"], "boom")
        self.assertEqual(body["code"], "unavailable")

    def test_unparseable_json_error_body_is_untouched(self):
        with override_settings(ROOT_URLCONF="tests.test_error_envelope"):
            res = self.client.get("/broken-json/")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.content, b"{broken")


class ErrorEnvelopeWireTests(ApiTestCase):
    """The client-facing pin: BYTES, never response.data - Django renders the body before the middleware chain, so a .data rewrite never reaches the wire."""

    def _wire_body(self, res):
        self.assertIn(b"application/json", res["Content-Type"].encode())
        return json.loads(res.content)

    def _assert_envelope_once(self, body, *, code):
        self.assertEqual(set(body), {"error", "code", "details"})
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"])
        self.assertEqual(body["code"], code)
        self.assertIsInstance(body["details"], dict)
        self.assertNotIn("detail", body)
        for value in body["details"].values():
            if isinstance(value, dict):
                self.assertFalse({"error", "code", "details"} <= set(value))

    def test_401_permission_bytes_are_envelope(self):
        res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(res.status_code, 401)
        self._assert_envelope_once(self._wire_body(res), code="not_authenticated")

    def test_400_validation_bytes_are_envelope(self):
        res = self.client.post(
            "/api/v1/account/register/", {"username": "wirepin"}, format="json"
        )
        self.assertEqual(res.status_code, 400)
        body = self._wire_body(res)
        self._assert_envelope_once(body, code="validation_error")
        self.assertEqual(body["error"], "Validation failed.")
        self.assertIsInstance(body["details"].get("password"), list)

    def test_403_permission_bytes_are_envelope(self):
        res = self.client.post("/api/v1/store/products/", {"name": "X"}, format="json")
        self.assertEqual(res.status_code, 403)
        body = self._wire_body(res)
        self._assert_envelope_once(body, code="permission_denied")
        self.assertEqual(body["error"], "Administrator access is required.")

    def test_guest_email_400_bytes_are_envelope(self):
        # [T-20261120-004] The guest refusal is gone; the guest-email gate is
        # now a validation 400, pinned on the wire for the same byte-level
        # reason: an ad-hoc body still has to reach the client enveloped once.
        product = self.make_product()
        self.seed_session_cart([(product, 1)])
        res = self.client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="envelope-guest-checkout",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(
            res.content,
            b'{"error":"guest_email is required","code":"validation_error",'
            b'"details":{}}',
        )
        self._assert_envelope_once(self._wire_body(res), code="validation_error")


class ErrorEnvelopeContract71Tests(ApiTestCase):
    """#71 wire contract per error class, through the real URLconf."""

    def _body(self, res):
        return json.loads(res.content)

    def _assert_envelope(self, res, status, code):
        self.assertEqual(res.status_code, status, res.content)
        body = self._body(res)
        self.assertEqual(set(body), {"error", "code", "details"})
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"])
        self.assertEqual(body["code"], code)
        self.assertIsInstance(body["details"], dict)
        self.assertNotIn("detail", body)
        return body

    def test_400_validation_field_errors_preserved_in_details(self):
        res = self.client.post(
            "/api/v1/account/register/", {"username": "contract71"}, format="json"
        )
        body = self._assert_envelope(res, 400, "validation_error")
        self.assertEqual(body["error"], "Validation failed.")
        self.assertIsInstance(body["details"]["password"], list)

    def test_401_auth_envelope_orders(self):
        self._assert_envelope(
            self.client.get("/api/v1/store/orders/"), 401, "not_authenticated"
        )

    def test_403_permission_envelope_products(self):
        self._assert_envelope(
            self.client.post("/api/v1/store/products/", {"name": "X"}, format="json"),
            403,
            "permission_denied",
        )

    def test_404_view_envelope_products(self):
        body = self._assert_envelope(
            self.client.get("/api/v1/store/products/does-not-exist-71/"),
            404,
            "not_found",
        )
        self.assertEqual(body["error"], "Product not found")
        self.assertEqual(body["details"], {})

    def test_404_unmatched_api_route_is_enveloped(self):
        # BASE (#71 pre-fix): this was text/html "<title>Not Found</title>".
        res = self.client.get("/api/nope-xyz-71/")
        body = self._assert_envelope(res, 404, "not_found")
        self.assertEqual(body["error"], "Not found.")
        self.assertEqual(res["Content-Type"], "application/json")

    def test_404_unmatched_non_api_route_stays_html(self):
        res = self.client.get("/nope-xyz-71/")
        self.assertEqual(res.status_code, 404)
        self.assertIn(b"text/html", res["Content-Type"].encode())
        self.assertNotIn(b'"code"', res.content)

    def test_405_method_not_allowed_envelope(self):
        self._assert_envelope(
            self.client.put("/api/v1/store/orders/checkout/", {}, format="json"),
            405,
            "method_not_allowed",
        )

    def test_429_throttle_envelope_preserves_retry_after(self):
        res = None
        for i in range(10):
            res = self.client.post(
                "/api/v1/account/register/",
                {"username": f"thr71-{i}"},
                format="json",
            )
            if res.status_code == 429:
                break
        self.assertIsNotNone(res)
        self._assert_envelope(res, 429, "throttled")
        retry_after = res.get("Retry-After")
        self.assertIsNotNone(retry_after)
        self.assertGreater(int(retry_after), 0)

    def test_500_unhandled_debug_off_leaks_no_traceback(self):
        self.client.raise_request_exception = False
        with override_settings(ROOT_URLCONF="tests.test_error_envelope", DEBUG=False):
            res = self.client.get("/boom71/")
        self.assertEqual(res.status_code, 500)
        self.assertNotIn(b"secret-traceback-marker", res.content)
        self.assertNotIn(b"Traceback", res.content)

    def test_malformed_json_body_is_validation_envelope(self):
        res = self.client.post(
            "/api/v1/account/register/",
            data="{broken",
            content_type="application/json",
        )
        body = self._assert_envelope(res, 400, "validation_error")
        self.assertIn("JSON parse error", body["error"])

    def test_nonobject_json_body_reads_as_missing_fields_cart(self):
        res = self.client.post(
            "/api/v1/store/cart/", data="[1,2]", content_type="application/json"
        )
        body = self._assert_envelope(res, 400, "validation_error")
        self.assertEqual(body["error"], "product_id is required")

    def test_success_response_is_not_enveloped(self):
        self.make_product()
        res = self.client.get("/api/v1/store/products/")
        self.assertEqual(res.status_code, 200, res.content)
        body = self._body(res)
        self.assertNotIn("code", body)
        self.assertIn("results", body)

    def test_strict_raises_on_adhoc_view_return(self):
        self.make_product()
        with override_settings(ERROR_ENVELOPE_STRICT=True):
            with self.assertLogs("common.errors", level="ERROR") as cm:
                with self.assertRaisesRegex(
                    NonEnvelopeErrorResponse,
                    r"\ANon-envelope error response from GET "
                    r"/api/v1/store/products/does-not-exist-71/: ad-hoc error body "
                    r"\(status 404\); raise a DRF exception instead\Z",
                ):
                    self.client.get("/api/v1/store/products/does-not-exist-71/")
        self.assertEqual(
            cm.output,
            [
                "ERROR:common.errors:Strict error envelope: ad-hoc error body "
                "would rewrite GET /api/v1/store/products/does-not-exist-71/ (status 404)"
            ],
        )

    def test_strict_raises_on_unmatched_api_route(self):
        with override_settings(ERROR_ENVELOPE_STRICT=True):
            with self.assertRaisesRegex(
                NonEnvelopeErrorResponse,
                r"\ANon-envelope error response from GET /api/nope-xyz-71/: "
                r"unmatched API route \(status 404\); "
                r"raise a DRF exception instead\Z",
            ):
                self.client.get("/api/nope-xyz-71/")

    def test_strict_defaults_false_when_setting_absent(self):
        # The getattr default is the production-safety pin: settings.py defines
        # the knob, but a missing attribute must mean rewrite, never raise.
        middleware = ErrorEnvelopeMiddleware(lambda request: None)
        response = HttpResponse(b"{}", status=400, content_type="application/json")
        with patch.object(common_errors, "settings", SimpleNamespace()):
            result = middleware._apply(
                response,
                {"error": "x", "code": "validation_error", "details": {}},
                None,
                "unit reason",
            )
        self.assertIs(result, response)
        self.assertEqual(
            json.loads(response.content),
            {"error": "x", "code": "validation_error", "details": {}},
        )
        self.assertEqual(response["Content-Type"], "application/json")

    def test_strict_no_request_message(self):
        middleware = ErrorEnvelopeMiddleware(lambda request: None)
        response = HttpResponse(b"{}", status=400, content_type="application/json")
        with patch.object(
            common_errors, "settings", SimpleNamespace(ERROR_ENVELOPE_STRICT=True)
        ):
            with self.assertRaisesRegex(
                NonEnvelopeErrorResponse,
                r"\ANon-envelope error response from <no request>: unit reason "
                r"\(status 400\); raise a DRF exception instead\Z",
            ):
                middleware._apply(
                    response,
                    {"error": "x", "code": "validation_error", "details": {}},
                    None,
                    "unit reason",
                )

    def test_slashless_api_url_redirects_instead_of_envelope_or_raise(self):
        # CommonMiddleware (outside the envelope middleware) owns the
        # APPEND_SLASH redirect; strict mode must not pre-empt it with a 500.
        for strict in (False, True):
            with override_settings(ERROR_ENVELOPE_STRICT=strict):
                res = self.client.get("/api/v1/store/products")
                self.assertEqual(res.status_code, 301, res.content)
                self.assertTrue(res["Location"].endswith("/api/v1/store/products/"))

    def test_append_slash_off_slashless_resolvable_url_is_envelope(self):
        # APPEND_SLASH=False: CommonMiddleware will not redirect, so the
        # unmatched-route envelope applies even though the slashed path exists.
        with override_settings(APPEND_SLASH=False):
            res = self.client.get("/api/v1/store/products")
            body = self._assert_envelope(res, 404, "not_found")
            self.assertEqual(body["error"], "Not found.")
            with override_settings(ERROR_ENVELOPE_STRICT=True):
                with self.assertRaisesRegex(
                    NonEnvelopeErrorResponse, "unmatched API route"
                ):
                    self.client.get("/api/v1/store/products")

    def test_slashless_unmatched_api_url_is_envelope_404(self):
        res = self.client.get("/api/nope-xyz-71")
        self._assert_envelope(res, 404, "not_found")

    def test_strict_allows_handler_enveloped_and_success(self):
        self.make_product()
        with override_settings(ERROR_ENVELOPE_STRICT=True):
            self._assert_envelope(
                self.client.get("/api/v1/store/orders/"), 401, "not_authenticated"
            )
            res = self.client.get("/api/v1/store/products/")
            self.assertEqual(res.status_code, 200, res.content)

    def test_handler_does_not_double_wrap_an_envelope(self):
        envelope = {"error": "x", "code": "custom_code", "details": {"a": "1"}}
        response = error_envelope_exception_handler(APIException(envelope), {})
        # DRF coerces leaf values to ErrorDetail (a str subclass); a double
        # wrap would nest code/details inside a fresh details dict instead.
        self.assertEqual(set(response.data), {"error", "code", "details"})
        self.assertEqual(str(response.data["code"]), "custom_code")
        self.assertEqual(str(response.data["details"]["a"]), "1")
