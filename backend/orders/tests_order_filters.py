"""The staff order list narrows by what was asked and refuses what it cannot match."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.test import override_settings

from accounts.tests_api_keys import key_client, make_key, staff_user
from common.testing import ApiTestCase
from orders.models import Order

LIST = "/api/v1/admin/orders/"
NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)


class OrderFilterTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        rows = [
            ("ORD-2026-AAAA0001", "pending", "pending", "unfulfilled"),
            ("ORD-2026-AAAA0002", "confirmed", "captured", "unfulfilled"),
            ("ORD-2026-BBBB0003", "shipped", "captured", "fulfilled"),
            ("ORD-2026-BBBB0004", "shipped", "partially_refunded", "fulfilled"),
        ]
        for hours, (number, status, payment, fulfilment) in enumerate(rows):
            order = Order.objects.create(
                user=self.user,
                order_number=number,
                status=status,
                payment_status=payment,
                fulfilment_status=fulfilment,
                total_amount=Decimal("10.00"),
            )
            Order.objects.filter(pk=order.pk).update(
                created_at=NOON + timedelta(hours=hours)
            )
        self.api = key_client(make_key(self.user, scopes=["orders.read"])[1])

    def found(self, **params):
        response = self.api.get(LIST, params)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], len(body["results"]))
        return [int(row["order_number"][-1]) for row in body["results"]]

    def test_each_filter(self):
        for params, expected in [
            ({}, [4, 3, 2, 1]),
            ({"status": "shipped"}, [4, 3]),
            ({"status": "delivered"}, []),
            ({"payment_status": "captured"}, [3, 2]),
            ({"fulfilment_status": "unfulfilled"}, [2, 1]),
            ({"q": "ORD-2026-AAAA0002"}, [2]),
            ({"q": "bbbb"}, [4, 3]),
            ({"q": " 0001 "}, [1]),
            ({"q": "%"}, []),
            ({"q": "_"}, []),
            ({"status": "shipped", "payment_status": "captured", "q": "b"}, [3]),
        ]:
            with self.subTest(params):
                self.assertEqual(self.found(**params), expected)

    def test_a_time_window_includes_its_start_and_not_its_end(self):
        for after, before, expected in [
            ("2026-12-01T13:00:00Z", None, [4, 3, 2]),
            (None, "2026-12-01T13:00:00Z", [1]),
            ("2026-12-01T13:00:00Z", "2026-12-01T14:00:00Z", [2]),
            # The same instant as 13:00 UTC, in India.
            ("2026-12-01T18:30:00+05:30", None, [4, 3, 2]),
            ("2026-12-02", None, []),
        ]:
            params = {"created_after": after, "created_before": before}
            with self.subTest(params):
                self.assertEqual(
                    self.found(**{k: v for k, v in params.items() if v}), expected
                )

    def test_what_cannot_match_is_refused(self):
        for name, value in [
            ("status", "shiped"),
            ("status", "SHIPPED"),
            ("status", ""),
            ("status", "captured"),
            ("payment_status", "paid"),
            ("fulfilment_status", "x"),
            ("created_after", "yesterday"),
            ("created_after", ""),
            ("created_before", "2026-02-30"),
            # An unescaped "+" arrives as a space.
            ("created_before", "2026-12-01T18:30:00 05:30"),
            ("q", ""),
            ("q", "x" * 21),
            ("q", "a\x00b"),
        ]:
            with self.subTest(name=name, value=value):
                response = self.api.get(LIST, {name: value})
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(name, response.json()["details"])

    def test_a_window_that_ends_before_it_starts_is_refused(self):
        for before in ("2026-12-01T12:00:00Z", "2026-11-01T12:00:00Z"):
            with self.subTest(before):
                response = self.api.get(
                    LIST,
                    {"created_after": "2026-12-01T12:00:00Z", "created_before": before},
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("created_before", response.json()["details"])

    def test_a_repeated_filter_is_refused_not_half_applied(self):
        response = self.api.get(f"{LIST}?status=pending&status=shipped")
        self.assertEqual(response.status_code, 400)
        self.assertIn("status", response.json()["details"])

    def test_a_date_outside_the_calendar_is_refused_in_any_server_zone(self):
        for zone, value in [
            ("Asia/Kolkata", "0001-01-01"),
            ("Asia/Kolkata", "0001-01-01T00:00:00+05:30"),
            ("America/New_York", "9999-12-31T23:00:00"),
            ("America/New_York", "9999-12-31T23:00:00-05:00"),
        ]:
            for name in ("created_after", "created_before"):
                with self.subTest(zone=zone, name=name, value=value):
                    with override_settings(TIME_ZONE=zone):
                        response = self.api.get(LIST, {name: value})
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertIn("out of range", response.json()["details"][name][0])

    def refusal(self, name, value):
        response = self.api.get(LIST, {name: value})
        self.assertEqual(response.status_code, 400, response.content)
        return response.json()["details"][name][0]

    def test_a_bad_choice_lists_the_allowed_values(self):
        for name, allowed in [
            ("status", "pending, confirmed, shipped, delivered, cancelled"),
            ("payment_status", "partially_refunded"),
            ("fulfilment_status", "unfulfilled, partially_fulfilled, fulfilled"),
        ]:
            with self.subTest(name):
                self.assertIn(allowed, self.refusal(name, "shiped"))

    def test_a_plus_that_arrived_as_a_space_says_how_to_send_it(self):
        for value in ("2026-12-01T00:00:00 05:30", "2026-12-01T00:00 0530"):
            with self.subTest(value):
                self.assertIn("%2B", self.refusal("created_after", value))
        self.assertNotIn("%2B", self.refusal("created_after", "2026-13-01 05:30"))

    def test_a_misspelt_filter_is_refused_for_every_caller(self):
        self.api_login(self.user.username)
        for client in (self.api, self.client):
            for name in ("fulfillment_status", "order_number", "Status", "_"):
                with self.subTest(client=client, name=name):
                    response = client.get(LIST, {name: "unfulfilled"})
                    self.assertEqual(response.status_code, 400, response.content)
                    message = response.json()["details"][name][0]
                    for known in ("fulfilment_status", "created_before", "page_size"):
                        self.assertIn(known, message)

    def test_paging_and_format_names_are_not_filters_to_refuse(self):
        params = {"page": 1, "page_size": 5, "format": "json"}
        self.assertEqual(self.found(**params), [4, 3, 2, 1])

    def test_paging_counts_the_filtered_orders(self):
        params = {"payment_status": "captured", "page_size": 1, "page": 2}
        body = self.api.get(LIST, params).json()
        self.assertEqual((body["count"], body["total_pages"]), (2, 2))
        self.assertEqual(body["results"][0]["order_number"], "ORD-2026-AAAA0002")

    def test_filters_do_not_widen_who_may_look(self):
        self.make_user(username="buyer")
        self.api_login("buyer")
        response = self.client.get(LIST, {"status": "nonsense"})
        self.assertEqual(response.status_code, 403)
