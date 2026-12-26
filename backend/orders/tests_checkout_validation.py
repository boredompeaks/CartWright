"""Checkout input hardening: every malformed client value is a 400 at the
boundary, before any order row or stock hold exists.

Owner-reported breaks: a NUL byte in ``phone`` reached the PostgreSQL INSERT
(psycopg DataError), a JSON list ``pincode`` hit ``.strip()`` in shipping
pricing, control bytes in ``Idempotency-Key`` reached the replay ORM query,
and several shape-invalid fields (plus junk keys) were accepted with a 201.
Each pin below is one literal repro; on the unhardened base they fail with
the quoted 500/201, never with the 400 they assert.
"""

import json
from urllib.parse import urlencode
from uuid import uuid4

from django.test import override_settings, tag

from common.testing import ApiTestCase
from orders.models import Order
from products.models import StockReservation

CHECKOUT_URL = "/api/v1/store/orders/checkout/"


@override_settings(COD_ENABLED=True)
@tag("orders")
class CheckoutInputValidationTests(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.seed_session_cart([(self.product, 1)])

    def post_checkout(self, idempotency_key=None, **overrides):
        # A fresh key per call: each subtest is a NEW submission, never a
        # keyed replay of the previous one.
        key = idempotency_key or f"checkout-validation-{uuid4().hex}"
        payload = self.checkout_payload(**overrides)
        return self.client.post(
            CHECKOUT_URL,
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def post_json(self, url, payload, **headers):
        # ASCII-escaped, so a lone surrogate reaches the server as a client sends it.
        return self.client.post(
            url, json.dumps(payload), content_type="application/json", **headers
        )

    def assert_refused(self, response):
        body = getattr(response, "data", response.content)
        self.assertEqual(response.status_code, 400, body)
        self.assertIn("error", response.data)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)

    # -- 1. phone NUL byte: base 500 (psycopg DataError at the INSERT) ------

    def test_phone_with_a_nul_byte_is_refused_before_the_insert(self):
        self.client.raise_request_exception = False
        response = self.post_checkout(phone="98765\x0043210")
        self.assert_refused(response)

    def test_nul_bytes_are_refused_in_every_text_field(self):
        # PostgreSQL text cannot store NUL: the boundary check covers every
        # shipping field, not just the ones a format pattern would catch.
        self.client.raise_request_exception = False
        for field in ("full_name", "address", "city", "state"):
            with self.subTest(field=field):
                self.assert_refused(self.post_checkout(**{field: "a\x00b"}))

    def test_coupon_code_that_is_not_clean_text_is_refused(self):
        # Base: a 500 from the coupon lookup (#315).
        self.client.raise_request_exception = False
        for code in ("a\x00b", "a\ud800b", ["X"], {"a": 1}, 5, False):
            with self.subTest(code=code):
                payload = self.checkout_payload(coupon_code=code)
                self.assert_refused(
                    self.post_json(
                        CHECKOUT_URL, payload, HTTP_IDEMPOTENCY_KEY=uuid4().hex
                    )
                )

    def test_coupon_endpoints_refuse_a_code_that_is_not_clean_text(self):
        self.client.raise_request_exception = False
        urls = ("/api/v1/store/orders/apply-coupon/", "/api/v1/store/cart/coupon/")
        for url in urls:
            for code in ("a\x00b", "a\ud800b", ["X"], {"a": 1}, 5):
                with self.subTest(url=url, code=code):
                    response = self.post_json(url, {"code": code})
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["error"], "Invalid coupon code")

    # -- 2. pincode JSON list: base 500 (AttributeError at .strip()) --------

    def test_pincode_json_list_is_refused_before_shipping_pricing(self):
        self.client.raise_request_exception = False
        response = self.post_checkout(pincode=["560001"])
        self.assert_refused(response)

    # -- 3. control bytes in Idempotency-Key: base 500 (ORM query, NUL) -----

    def test_idempotency_key_control_bytes_are_refused_before_the_query(self):
        self.client.raise_request_exception = False
        response = self.post_checkout(idempotency_key="\x00\x01\x1f")
        self.assert_refused(response)

    # -- 4. shape-invalid fields that used to 201 ---------------------------

    def test_full_name_must_be_a_string(self):
        for value in (["Buyer Person"], 123):
            with self.subTest(value=value):
                self.assert_refused(self.post_checkout(full_name=value))

    def test_blank_full_name_is_refused(self):
        self.assert_refused(self.post_checkout(full_name="   "))

    def test_address_city_and_state_must_be_strings(self):
        for field, value in (
            ("address", ["12 Rose Lane"]),
            ("city", 123),
            ("state", {"name": "Maharashtra"}),
        ):
            with self.subTest(field=field):
                self.assert_refused(self.post_checkout(**{field: value}))

    def test_phone_must_be_a_string_of_10_to_15_digits(self):
        for value in (["9876543210"], "1"):
            with self.subTest(value=value):
                self.assert_refused(self.post_checkout(phone=value))

    def test_pincode_must_be_a_six_digit_indian_pincode(self):
        for value in ("000000", "ABCDEF", "40001", "4000011"):
            with self.subTest(value=value):
                self.assert_refused(self.post_checkout(pincode=value))

    def test_padded_pincode_is_normalized_not_refused(self):
        # The storefront validates the trimmed value but submits the field as
        # typed; pricing always normalized it. The trimmed pincode is what is
        # checked, priced and persisted.
        for value in (" 400001", "400001 ", " 400001 "):
            with self.subTest(value=value):
                response = self.post_checkout(pincode=value)
                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(response.data["pincode"], "400001")

    def _post_encoded(self, encoding, client=None, **overrides):
        payload = self.checkout_payload(**overrides)
        key = f"checkout-validation-{uuid4().hex}"
        if encoding == "urlencoded":
            return (client or self.client).post(
                CHECKOUT_URL,
                urlencode(payload),
                content_type="application/x-www-form-urlencoded",
                HTTP_IDEMPOTENCY_KEY=key,
            )
        return (client or self.client).post(
            CHECKOUT_URL,
            payload,
            format="multipart",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_urlencoded_checkout_is_still_accepted(self):
        # request.data is a QueryDict here; normalizing the pincode must not
        # rebuild it as a plain dict (which would expose every stored list).
        response = self._post_encoded("urlencoded", pincode=" 400001 ")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Order.objects.count(), 1)

    def test_multipart_guest_checkout_is_still_accepted(self):
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        response = self._post_encoded(
            "multipart",
            client=guest,
            guest_email="guest@example.com",
            pincode="400001",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Order.objects.count(), 1)

    def test_explicit_null_payment_method_is_refused(self):
        self.assert_refused(self.post_checkout(payment_method=None))

    def test_format_refusals_name_the_offending_field(self):
        # The API error payload is the external contract: the message names
        # the field and the expected shape, so a client can show it verbatim.
        phone = self.post_checkout(phone="1")
        self.assert_refused(phone)
        self.assertEqual(phone.data["error"], "phone must be 10 to 15 digits")

        pincode = self.post_checkout(pincode="ABCDEF")
        self.assert_refused(pincode)
        self.assertEqual(pincode.data["error"], "pincode must be a 6-digit pincode")

    def test_blank_payment_method_still_means_prepaid(self):
        response = self.post_checkout(payment_method="  ")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["payment_method"], "prepaid")

    # -- 5. junk Idempotency-Key values that used to 201 --------------------

    def test_idempotency_key_must_be_a_safe_ascii_token(self):
        for value in ("\u200b", "\U0001f600", "dup-a, dup-b"):
            with self.subTest(value=value):
                self.assert_refused(self.post_checkout(idempotency_key=value))

    def test_idempotency_key_newline_is_refused(self):
        self.assert_refused(self.post_checkout(idempotency_key="dup-a\ndup-b"))

    def test_idempotency_key_edge_whitespace_is_refused(self):
        # The allowlist runs on the raw header: stripping first would let
        # non-ASCII edge whitespace (NBSP) through as a clean token.
        for value in ("checkout-abc\u00a0", " checkout-abc", "checkout-abc "):
            with self.subTest(value=value):
                self.assert_refused(self.post_checkout(idempotency_key=value))

    def test_idempotency_key_length_is_bounded(self):
        self.assert_refused(self.post_checkout(idempotency_key="x" * 129))
        accepted = self.post_checkout(idempotency_key="x" * 128)
        self.assertEqual(accepted.status_code, 201, accepted.data)

    # -- valid-input regression --------------------------------------------

    def test_a_valid_checkout_still_mints_the_order_and_its_hold(self):
        response = self.post_checkout()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(StockReservation.objects.count(), 1)
        self.assertEqual(response.data["payment_method"], "prepaid")

    def test_a_valid_phone_with_separators_is_still_accepted(self):
        for phone in ("98765 43210", "98765-43210"):
            with self.subTest(phone=phone):
                response = self.post_checkout(phone=phone)
                self.assertEqual(response.status_code, 201, response.data)

    def test_a_valid_punctuated_idempotency_key_is_still_accepted(self):
        response = self.post_checkout(idempotency_key="retry_1.2:checkout-abc")
        self.assertEqual(response.status_code, 201, response.data)

    def test_payment_method_is_still_normalized_when_present(self):
        response = self.post_checkout(payment_method=" COD ")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["payment_method"], "cod")
