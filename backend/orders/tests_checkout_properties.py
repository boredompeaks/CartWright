"""Property tests for the checkout rules that need no database."""

from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase
from hypothesis import given, settings
from hypothesis import strategies as st

from orders.checkout.cart_lines import cart_line_rejection, public_unit_price
from orders.checkout.coupons import coupon_merchandise_discount
from orders.checkout.inputs import (
    SHIPPING_FIELDS,
    expected_total,
    requested_payment_method,
    requested_shipping_code,
    validate_checkout_payload,
)
from orders.models import Coupon

# Derandomized: a CI run must not go red on an example the last run never drew.
PROPERTY = settings(derandomize=True, deadline=None, database=None)

money = st.decimals(
    min_value=Decimal("0.00"),
    max_value=Decimal("99999999.99"),
    places=2,
).map(abs)  # hypothesis can draw -0.00
digits = st.text("0123456789", min_size=10, max_size=15)
words = st.text("abcdefghij ", min_size=1, max_size=15).filter(str.strip)
payloads = st.fixed_dictionaries(
    {
        "full_name": words,
        "phone": digits,
        "address": words,
        "city": words,
        "state": words,
        "pincode": st.integers(100000, 999999).map(str),
    }
)


class DiscountProperties(SimpleTestCase):
    @PROPERTY
    @given(
        kind=st.sampled_from(["percentage", "fixed", Coupon.FREE_SHIPPING]),
        value=money,
        cap=st.none() | money,
        subtotal=money,
    )
    def test_discount_stays_between_zero_and_the_subtotal(
        self, kind, value, cap, subtotal
    ):
        if kind == "percentage":
            value = min(value, Decimal("100.00"))
        coupon = Coupon(discount_type=kind, discount_value=value, maximum_discount=cap)

        discount = coupon_merchandise_discount(coupon, subtotal)

        self.assertGreaterEqual(discount, Decimal("0.00"))
        self.assertLessEqual(discount, subtotal)
        self.assertGreaterEqual(discount.as_tuple().exponent, -2)
        if kind == Coupon.FREE_SHIPPING:
            self.assertEqual(discount, 0)
        if kind == "percentage" and cap is not None:
            self.assertLessEqual(discount, cap)


class InputProperties(SimpleTestCase):
    @PROPERTY
    @given(amount=money)
    def test_a_plain_money_string_round_trips(self, amount):
        total, rejection = expected_total({"expected_total": str(amount)})

        self.assertIsNone(rejection)
        self.assertEqual(total, amount)

    @PROPERTY
    @given(
        raw=st.none()
        | st.integers()
        | st.floats(allow_nan=True)
        | st.text().map(lambda text: "-" + text)
    )
    def test_anything_else_as_a_total_is_a_400(self, raw):
        total, rejection = expected_total({"expected_total": raw})

        self.assertIsNone(total)
        self.assertEqual(rejection.status_code, 400)

    @PROPERTY
    @given(
        method=st.sampled_from(["prepaid", "cod"]),
        left=st.sampled_from(["", " ", "\t"]),
        right=st.sampled_from(["", " ", "\n"]),
        shout=st.booleans(),
    )
    def test_payment_method_ignores_case_and_padding(self, method, left, right, shout):
        raw = left + (method.upper() if shout else method) + right

        self.assertEqual(
            requested_payment_method({"payment_method": raw}), (method, None)
        )

    @PROPERTY
    @given(raw=st.none() | st.text() | st.integers())
    def test_shipping_code_is_none_or_a_trimmed_non_empty_string(self, raw):
        code = requested_shipping_code({"shipping_method": raw})

        if code is not None:
            self.assertEqual(code, code.strip())
            self.assertTrue(code)

    @PROPERTY
    @given(body=payloads)
    def test_a_well_formed_payload_is_accepted(self, body):
        self.assertIsNone(validate_checkout_payload(body))

    @PROPERTY
    @given(body=payloads, field=st.sampled_from(SHIPPING_FIELDS))
    def test_a_missing_field_is_named(self, body, field):
        del body[field]

        rejection = validate_checkout_payload(body)

        self.assertEqual(rejection.data, {"error": f"{field} is required"})


class LineProperties(SimpleTestCase):
    @PROPERTY
    @given(
        rows=st.lists(st.tuples(st.booleans(), st.none() | money), max_size=6),
        column_price=money,
    )
    def test_a_legacy_line_charges_the_cheapest_active_positive_price(
        self, rows, column_price
    ):
        variants = [SimpleNamespace(is_active=a, price=p) for a, p in rows]
        product = SimpleNamespace(
            price=column_price,
            variants=SimpleNamespace(all=lambda: variants),
        )
        priced = [p for a, p in rows if a and p is not None and p > 0]

        self.assertEqual(public_unit_price(product), min(priced, default=None))

    @PROPERTY
    @given(
        ids=st.lists(st.integers(1, 1000), min_size=1, max_size=6, unique=True),
        data=st.data(),
    )
    def test_a_delisted_refusal_does_not_depend_on_line_order(self, ids, data):
        products = [SimpleNamespace(id=i, name=f"p{i}") for i in ids]
        shuffled = data.draw(st.permutations(products))

        first = cart_line_rejection(list(products), [])
        second = cart_line_rejection(list(shuffled), [])

        self.assertEqual(first.data, second.data)
        self.assertEqual(first.data["code"], "item_unavailable")
        self.assertEqual(
            [p["id"] for p in first.data["details"]["products"]], sorted(ids)
        )
