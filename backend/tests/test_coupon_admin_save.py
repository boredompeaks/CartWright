import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.admin.models import ADDITION, LogEntry
from django.db import connection
from django.db.models import F
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from common.models import AuditEvent
from common.testing import ApiTestCase
from orders.admin import CouponAdmin
from orders.models import Coupon

ADD_URL = "/admin/orders/coupon/add/"


def coupon_form(code, **overrides):
    start = timezone.localtime() - timedelta(days=1)
    end = start + timedelta(days=2)
    data = {
        "code": code,
        "discount_type": "percentage",
        "discount_value": "15",
        "minimum_order_amount": "100",
        "maximum_discount": "",
        "active": "on",
        "valid_from_0": start.strftime("%Y-%m-%d"),
        "valid_from_1": "00:00:00",
        "valid_until_0": end.strftime("%Y-%m-%d"),
        "valid_until_1": "00:00:00",
        "usage_limit": "5",
    }
    data.update(overrides)
    return data


class CouponAdminAddTests(ApiTestCase):
    def test_add_form_stores_the_coupon_and_audits_it_once(self):
        self.client.force_login(self.make_staff())

        response = self.client.post(ADD_URL, coupon_form("NEW15"))

        self.assertRedirects(
            response, "/admin/orders/coupon/", fetch_redirect_response=False
        )
        coupon = Coupon.objects.get(code="NEW15")
        self.assertEqual(coupon.discount_value, Decimal("15"))
        self.assertEqual(coupon.usage_limit, 5)
        self.assertEqual(coupon.used_count, 0)
        entry = LogEntry.objects.get(object_id=str(coupon.pk))
        self.assertEqual(entry.action_flag, ADDITION)
        events = AuditEvent.objects.filter(detail__model="orders.coupon")
        self.assertEqual(
            [(e.event_type, e.detail["object_id"]) for e in events],
            [("staff.admin_addition", str(coupon.pk))],
        )


@skipUnlessDBFeature("has_select_for_update")
class CouponAdminEditRaceTests(TransactionTestCase):
    """A redemption committing while the admin's save is in flight survives it."""

    make_coupon = ApiTestCase.make_coupon
    make_staff = ApiTestCase.make_staff
    make_user = ApiTestCase.make_user

    def setUp(self):
        self.client.force_login(self.make_staff())
        self.coupon = self.make_coupon(code="RACE", used_count=2)

    def post_while_redeeming(self, url, data):
        original = CouponAdmin.save_form

        def redeem():
            try:
                Coupon.objects.filter(pk=self.coupon.pk).update(
                    used_count=F("used_count") + 1
                )
            finally:
                connection.close()

        def save_form(model_admin, request, form, change):
            thread = threading.Thread(target=redeem)
            thread.start()
            thread.join(timeout=10)
            return original(model_admin, request, form, change)

        with mock.patch.object(CouponAdmin, "save_form", save_form):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.coupon.refresh_from_db()

    def test_change_form_keeps_the_redemption(self):
        self.post_while_redeeming(
            f"/admin/orders/coupon/{self.coupon.pk}/change/", coupon_form("RACE")
        )

        self.assertEqual(self.coupon.discount_value, Decimal("15"))
        self.assertEqual(self.coupon.used_count, 3)

    def test_list_grid_keeps_the_redemption(self):
        self.post_while_redeeming(
            "/admin/orders/coupon/",
            {
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "1",
                "form-0-id": str(self.coupon.pk),
                "_save": "Save",
            },
        )

        self.assertFalse(self.coupon.active)
        self.assertEqual(self.coupon.used_count, 3)
