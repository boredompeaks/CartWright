"""Real responses of the main flows against the published schema and code list."""

import json
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from uuid import uuid4

import razorpay
import yaml
from django.utils import timezone
from jsonschema import Draft202012Validator

from accounts.tests_api_keys import enrol, key_client, make_key, staff_user
from common.error_codes import ErrorCode
from common.testing import ApiTestCase
from orders.checkout import placement
from orders.models import Order, Refund
from shipping.models import ShippingMethod, ShippingRate
from tests.test_openapi_schema import COMMITTED_OPENAPI, _as_json_schema

CONTRACT_DOC = Path(__file__).resolve().parents[1] / "docs" / "api-contract.md"
DOCUMENT = yaml.safe_load(COMMITTED_OPENAPI.read_text(encoding="utf-8"))
# Every key that carries money. The payment ``amount`` is the gateway's minor units.
MONEY_KEY = re.compile(
    r"^(price|subtotal|discount|final_total|total|refunded_total|refundable_remaining"
    r"|amount|amount_in_rupees|[a-z]+_amount)$"
)


def _published_operation(method, path):
    path = path.split("?")[0]
    matches = [
        template
        for template in DOCUMENT["paths"]
        if re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", template), path)
    ]
    # A literal segment beats a parameter, as URL resolution does.
    template = min(matches, key=lambda found: found.count("{"))
    return DOCUMENT["paths"][template][method.lower()]


class ContractTestCase(ApiTestCase):
    def call(self, client, method, path, body=None, *, status, code=None, **headers):
        response = getattr(client, method)(path, body, format="json", **headers)
        where = f"{method.upper()} {path}"
        self.assertEqual(response.status_code, status, f"{where} {response.content!r}")
        declared = _published_operation(method, path)["responses"]
        self.assertIn(str(status), declared, f"{where} does not publish {status}")
        payload = json.loads(response.content)
        schema = declared[str(status)]["content"]["application/json"]["schema"]
        validator = Draft202012Validator(
            _as_json_schema(
                schema,
                DOCUMENT["components"]["schemas"],
                direction="response",
                strict=True,
            )
        )
        errors = [
            f"{list(e.path)}: {e.message}" for e in validator.iter_errors(payload)
        ]
        self.assertEqual(errors, [], where)
        self._assert_money_is_text(payload, where, path)
        if code is not None:
            self.assertEqual(payload["code"], code, f"{where} {payload}")
        elif status >= 400:
            self.assertIn(payload["code"], set(ErrorCode), where)
        return payload

    def _assert_money_is_text(self, node, where, path):
        if isinstance(node, list):
            for value in node:
                self._assert_money_is_text(value, where, path)
            return
        if not isinstance(node, dict):
            self.assertNotIsInstance(node, float, where)
            return
        for key, value in node.items():
            minor_units = key == "amount" and path.endswith("/orders/payment/")
            if MONEY_KEY.match(key) and not minor_units and value is not None:
                self.assertRegex(str(value), r"^-?\d+\.\d\d$", f"{where} {key}")
                self.assertIsInstance(value, str, f"{where} {key}")
            self._assert_money_is_text(value, where, path)

    def setUp(self):
        self.gateway = self.razorpay_mock()
        self.gateway.refund.create.side_effect = lambda *a, **k: {
            "id": f"rfnd_{uuid4().hex[:12]}",
            "status": "processed",
        }
        self.product = self.make_product(price="500.00", stock=10)
        self.method = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(method=self.method, amount=Decimal("49.00"))

    def paid_order(self, user, number="1", **fields):
        return Order.objects.create(
            user=user,
            order_number=f"ORD-2026-CONTRACT{number}",
            status=fields.pop("status", "confirmed"),
            payment_status="captured",
            total_amount=Decimal("1000.00"),
            razorpay_payment_id=f"pay_CONTRACT{number}",
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            **fields,
        )


class SignInContractTests(ContractTestCase):
    def test_both_sign_ins_and_the_cookie_refresh(self):
        self.make_user()
        credentials = {"username": "buyer", "password": "S3cure-Passphrase!"}
        url = "/api/v1/account/storefront/login/"
        self.call(
            self.client,
            "post",
            url,
            {**credentials, "password": "wrong"},
            status=401,
            code="not_authenticated",
        )
        self.call(self.client, "post", url, credentials, status=200)
        refreshed = self.call(
            self.client, "post", "/api/v1/account/token/refresh/", {}, status=200
        )
        self.assertNotIn("refresh", refreshed)

    def test_a_second_factor_is_named_when_missing_or_wrong(self):
        staff_user()
        credentials = {"username": "operator", "password": "S3cure-Passphrase!"}
        self.call(
            self.client,
            "post",
            "/api/v1/account/storefront/login/",
            credentials,
            status=403,
            code="mfa_required",
        )
        login = "/api/v1/account/login/"
        self.call(
            self.client, "post", login, credentials, status=400, code="mfa_required"
        )
        self.call(
            self.client,
            "post",
            login,
            {**credentials, "totp": "000000"},
            status=400,
            code="mfa_code_invalid",
        )


class ShoppingContractTests(ContractTestCase):
    def add(self, quantity, status, code=None, client=None):
        return self.call(
            client or self.client,
            "post",
            "/api/v1/store/cart/",
            {"product_id": self.product.id, "quantity": quantity},
            status=status,
            code=code,
        )

    def place(self, status, code=None, key="contract-1", **overrides):
        return self.call(
            self.client,
            "post",
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(**overrides),
            status=status,
            code=code,
            **({"HTTP_IDEMPOTENCY_KEY": key} if key else {}),
        )

    def test_cart(self):
        self.make_coupon()
        item = self.add(1, 201)["items"][0]["id"]
        self.add(50, 400, "out_of_stock")
        coupon = "/api/v1/store/cart/coupon/"
        refused = {"code": "NOPE"}
        self.call(
            self.client, "post", coupon, refused, status=400, code="coupon_refused"
        )
        self.call(self.client, "post", coupon, {"code": "SAVE10"}, status=200)
        url = f"/api/v1/store/cart/{item}/"
        self.call(self.client, "patch", url, {"quantity": 2}, status=200)
        self.call(self.client, "get", "/api/v1/store/cart/", status=200)
        self.call(self.client, "delete", url, status=200)

    def test_guest_checkout_and_payment(self):
        self.add(1, 201)
        email = {"guest_email": "asha@example.com"}
        self.place(400, "idempotency_key_required", key=None, **email)
        self.place(409, "total_changed", key="other", expected_total="1.00", **email)
        self.place(400, "shipping_unavailable", shipping_method="nope", **email)
        order = self.place(201, **email)
        token = {"HTTP_X_GUEST_ORDER_TOKEN": order["guest_token"]}
        self.assertIsNone(order["coupon"])
        self.assertNotIn("guest_token", self.place(200, **email))
        self.place(409, "idempotency_key_reused", city="Pune", **email)
        self.call(
            self.client, "get", "/api/v1/store/orders/guest/", status=200, **token
        )
        intent = self.call(
            self.client,
            "post",
            "/api/v1/store/orders/payment/",
            {"order_id": order["id"]},
            status=200,
            **token,
        )
        self.assertEqual(intent["amount_in_rupees"], "549.00")
        self.call(
            self.client,
            "post",
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order["id"],
                "razorpay_order_id": intent["razorpay_order_id"],
                "razorpay_payment_id": "pay_CONTRACT",
                "razorpay_signature": "sig",
            },
            status=200,
            **token,
        )

    def test_a_cart_that_keeps_changing_is_named(self):
        self.add(1, 201)
        stale = mock.patch.object(
            placement, "_create_order_atomically", return_value=placement._STALE_CART
        )
        with stale:
            self.place(409, "cart_changed", guest_email="asha@example.com")
        self.assertFalse(Order.objects.exists())

    def test_order_history(self):
        self.make_user()
        self.api_login()
        self.add(1, 201)
        order = self.place(201)
        self.call(self.client, "get", "/api/v1/store/orders/", status=200)
        url = f"/api/v1/store/orders/{order['id']}/"
        self.call(self.client, "get", url, status=200)


class AfterSaleContractTests(ContractTestCase):
    def test_return_and_refund_request(self):
        buyer = self.make_user()
        self.api_login()
        delivered = self.paid_order(
            buyer, status="delivered", fulfilment_status="delivered"
        )
        body = {
            "order_number": delivered.order_number,
            "reason_code": "damaged",
            "reason_note": "Seal broken",
        }
        returns = "/api/v1/store/orders/returns/"
        self.call(self.client, "post", returns, body, status=201)
        self.call(self.client, "post", returns, body, status=409)
        url = f"/api/v1/store/orders/{delivered.pk}/refund-request/"
        asked = {"reason": "Seal broken"}
        self.call(self.client, "post", url, asked, status=201)
        self.call(self.client, "post", url, asked, status=409, code="refund_pending")

    def refund(self, client, order, name, status, code=None, amount="10.00"):
        return self.call(
            client,
            "post",
            f"/api/v1/admin/orders/{order.pk}/refund/",
            {"amount": amount, "reason": "damaged"},
            status=status,
            code=code,
            HTTP_IDEMPOTENCY_KEY=name,
        )

    def test_staff_refunds(self):
        operator = staff_user()
        order = self.paid_order(operator)
        client = self.fresh_client()
        enrol(operator)
        self.api_login("operator", client=client)
        receipt = self.refund(client, order, "r1", 201)
        self.assertEqual(receipt["refund"]["amount"], "10.00")
        self.assertEqual(receipt["refundable_remaining"], "990.00")
        self.refund(client, order, "r1", 200)
        self.refund(client, order, "r1", 409, "idempotency_key_reused", "11.00")
        self.refund(client, order, "r2", 409, "refund_over_balance", "999.00")
        self.gateway.refund.create.side_effect = razorpay.errors.BadRequestError("no")
        self.refund(client, order, "r3", 409, "refund_failed")
        self.gateway.refund.create.side_effect = TimeoutError()
        self.refund(client, order, "r4", 502, "refund_unclear")
        self.refund(client, order, "r4", 409, "request_in_progress")
        lapsed = timezone.now() - timedelta(minutes=1)
        Refund.objects.filter(status="pending").update(reserved_until=lapsed)
        self.refund(client, order, "r5", 409, "refund_pending")
        self.assertEqual(Refund.objects.filter(status="processed").count(), 1)

    def test_key_refunds_and_keyless_writes(self):
        operator = staff_user()
        order = self.paid_order(operator)
        _, secret = make_key(operator)
        client = key_client(secret)
        receipt = self.refund(client, order, "k1", 201)
        self.assertEqual(receipt["refunded_total"], "10.00")
        self.refund(client, order, "k2", 400, "api_key_limit", "100.01")
        self.call(
            client,
            "post",
            f"/api/v1/admin/orders/{order.pk}/cancel/",
            {},
            status=400,
            code="idempotency_key_required",
        )
        self.call(
            client,
            "patch",
            f"/api/v1/store/products/{self.product.slug}/",
            {"description": "New"},
            status=400,
            code="idempotency_key_required",
        )


class PublishedCodeTests(ApiTestCase):
    def test_the_docs_table_lists_exactly_the_codes_in_the_source(self):
        section = CONTRACT_DOC.read_text(encoding="utf-8").split("### Error codes")[1]
        documented = re.findall(r"^\| `([a-z_]+)` \|", section, re.M)
        self.assertEqual(sorted(documented), sorted(map(str, ErrorCode)))
