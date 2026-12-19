from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, User
from django.core import mail
from django.db import connection, transaction
from django.db.utils import DatabaseError
from rest_framework.throttling import ScopedRateThrottle

from common.models import AuditEvent
from common.testing import ApiTestCase, extract_link_params
from orders.models import Order
from products.models import Product, StockMovement


class AuditEventModelTests(ApiTestCase):
    def test_record_derives_category_and_stores_payload(self):
        event = AuditEvent.record(
            AuditEvent.EventType.AUTH_REGISTERED,
            detail={"username": "buyer"},
        )
        self.assertEqual(event.category, AuditEvent.Category.AUTH)
        self.assertEqual(event.event_type, "auth.registered")
        self.assertIsNone(event.actor)
        self.assertEqual(event.detail, {"username": "buyer"})
        self.assertEqual(
            str(event), f"{event.created_at:%Y-%m-%d %H:%M:%S} auth.registered"
        )

    def test_record_rejects_unknown_prefix(self):
        with self.assertRaises(ValueError):
            AuditEvent.record("bogus.event")

    def test_anonymous_actor_stores_null(self):
        event = AuditEvent.record(
            AuditEvent.EventType.PAYMENT_VERIFIED, actor=AnonymousUser()
        )
        self.assertIsNone(event.actor)

    def test_updates_are_forbidden(self):
        event = AuditEvent.record(AuditEvent.EventType.ORDER_CREATED)
        event.detail = {"tampered": True}
        with self.assertRaises(ValueError):
            event.save()
        event.refresh_from_db()
        self.assertEqual(event.detail, {})

    def test_deletes_are_forbidden(self):
        event = AuditEvent.record(AuditEvent.EventType.ORDER_CREATED)
        with self.assertRaises(ValueError):
            event.delete()
        self.assertTrue(AuditEvent.objects.filter(pk=event.pk).exists())

    def test_queryset_updates_are_forbidden(self):
        event = AuditEvent.record(AuditEvent.EventType.ORDER_CREATED)
        with self.assertRaises(ValueError):
            AuditEvent.objects.filter(pk=event.pk).update(detail={"tampered": True})
        event.refresh_from_db()
        self.assertEqual(event.detail, {})

    def test_queryset_deletes_are_forbidden(self):
        event = AuditEvent.record(AuditEvent.EventType.ORDER_CREATED)
        with self.assertRaises(ValueError):
            AuditEvent.objects.filter(pk=event.pk).delete()
        self.assertTrue(AuditEvent.objects.filter(pk=event.pk).exists())

    def test_bulk_update_is_forbidden(self):
        event = AuditEvent.record(AuditEvent.EventType.ORDER_CREATED)
        event.detail = {"tampered": True}
        with self.assertRaises(ValueError):
            AuditEvent.objects.bulk_update([event], ["detail"])
        event.refresh_from_db()
        self.assertEqual(event.detail, {})

    def test_bulk_create_is_forbidden(self):
        before = AuditEvent.objects.count()
        with self.assertRaises(ValueError):
            AuditEvent.objects.bulk_create(
                [
                    AuditEvent(
                        category=AuditEvent.Category.AUTH,
                        event_type=AuditEvent.EventType.AUTH_LOGIN,
                    )
                ]
            )
        self.assertEqual(AuditEvent.objects.count(), before)

    def test_events_outlive_deleted_order_and_actor(self):
        self.make_user("buyer")
        _, token = self.api_login()
        product = self.make_product(stock=10)
        self.seed_session_cart([(product, 2)])
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        order_id = res.data["id"]

        self.auth(None)
        # Order.user is PROTECT (financial records outlive the login), so the
        # two SET_NULLs are exercised separately: the order is deleted on its
        # own, then the account, which owns nothing by then.
        Order.objects.filter(pk=order_id).delete()
        User.objects.get(username="buyer").delete()

        event = AuditEvent.objects.get(event_type=AuditEvent.EventType.ORDER_CREATED)
        self.assertIsNone(event.order)
        self.assertIsNone(event.actor)
        self.assertEqual(event.detail["order_id"], order_id)


class AuditEventDatabaseImmutabilityTests(ApiTestCase):
    """The ORM manager guards every engine; PostgreSQL adds a trigger."""

    def setUp(self):
        self.event = AuditEvent.record(AuditEvent.EventType.ORDER_CREATED)

    def assert_append_only_queryset(self):
        # SQLite has no trigger backstop, so prove the cross-database ORM
        # guard here. The import is local and guarded so this test still
        # fails by assertion on a tree without the queryset guard.
        try:
            from common.querysets import AppendOnlyQuerySet
        except ImportError:
            self.fail("AuditEvent.objects is not an AppendOnlyQuerySet manager")
        self.assertIsInstance(AuditEvent.objects.all(), AppendOnlyQuerySet)

    def test_raw_sql_update_is_refused(self):
        self.assert_append_only_queryset()
        if connection.vendor == "postgresql":
            with self.assertRaises(DatabaseError):
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "UPDATE common_auditevent SET detail = %s WHERE id = %s",
                            ['{"tampered": true}', self.event.pk],
                        )
            self.event.refresh_from_db()
            self.assertEqual(self.event.detail, {})

    def test_raw_sql_delete_is_refused(self):
        self.assert_append_only_queryset()
        if connection.vendor == "postgresql":
            with self.assertRaises(DatabaseError):
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "DELETE FROM common_auditevent WHERE id = %s",
                            [self.event.pk],
                        )
            self.assertTrue(AuditEvent.objects.filter(pk=self.event.pk).exists())


class OrderPaymentTrailTests(ApiTestCase):
    def setUp(self):
        self.user = self.make_user("buyer")
        _, self.token = self.api_login()
        self.product = self.make_product(stock=10)

    def _checkout(self, **overrides):
        self.seed_session_cart([(self.product, 2)])
        res = self.checkout(**overrides)
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["id"]

    def _start_payment(self, order_id):
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order_id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)

    def _verify(self, order_id, **overrides):
        payload = {
            "razorpay_order_id": "order_TEST0001",
            "razorpay_payment_id": "pay_TEST0001",
            "razorpay_signature": "sig",
            "order_id": order_id,
        }
        payload.update(overrides)
        return self.client.post(
            "/api/v1/store/orders/payment/verify/", payload, format="json"
        )

    def test_order_created_event_names_actor_order_and_total(self):
        order_id = self._checkout()
        event = AuditEvent.objects.get(event_type=AuditEvent.EventType.ORDER_CREATED)
        self.assertEqual(event.category, AuditEvent.Category.ORDER)
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.order_id, order_id)
        self.assertEqual(event.detail["order_id"], order_id)
        self.assertEqual(event.detail["total_amount"], "999.98")
        self.assertEqual(event.detail["item_count"], 1)
        self.assertIsNone(event.detail["coupon"])

    def test_checkout_rolls_back_together_with_trail(self):
        self.seed_session_cart([(self.product, 2)])
        self.client.raise_request_exception = False
        with patch.object(AuditEvent, "record", side_effect=RuntimeError("down")):
            res = self.checkout()
        self.assertEqual(res.status_code, 500)
        self.assertEqual(AuditEvent.objects.count(), 1)
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).exists()
        )
        self.assertEqual(Order.objects.count(), 0)

    def test_payment_initiated_recorded_once_per_intent(self):
        order_id = self._checkout()
        self.razorpay_mock()
        self._start_payment(order_id)
        self._start_payment(order_id)
        events = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_INITIATED
        )
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.category, AuditEvent.Category.PAYMENT)
        self.assertEqual(event.order_id, order_id)
        self.assertEqual(event.detail["razorpay_order_id"], "order_TEST0001")

    def test_verified_payment_writes_payment_and_order_events(self):
        order_id = self._checkout()
        self.razorpay_mock()
        self._start_payment(order_id)
        res = self._verify(order_id)
        self.assertEqual(res.status_code, 200, res.data)

        verified = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_VERIFIED
        )
        self.assertEqual(verified.order_id, order_id)
        self.assertEqual(verified.detail["razorpay_payment_id"], "pay_TEST0001")
        paid = AuditEvent.objects.get(event_type=AuditEvent.EventType.ORDER_PAID)
        self.assertEqual(paid.order_id, order_id)
        self.assertEqual(paid.detail["total_amount"], "999.98")

    def test_verify_rolls_back_together_with_trail(self):
        order_id = self._checkout()
        self.razorpay_mock()
        self._start_payment(order_id)
        self.client.raise_request_exception = False
        with patch.object(AuditEvent, "record", side_effect=RuntimeError("down")):
            res = self._verify(order_id)
        self.assertEqual(res.status_code, 500)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type__in=[
                    AuditEvent.EventType.PAYMENT_VERIFIED,
                    AuditEvent.EventType.ORDER_PAID,
                ]
            ).count(),
            0,
        )
        order = Order.objects.get(pk=order_id)
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertEqual(AuditEvent.objects.count(), 3)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_signature_rejection_is_recorded_and_order_stays_pending(self):
        order_id = self._checkout()
        client_mock = self.razorpay_mock()
        self.razorpay_fail_signature(client_mock)
        res = self._verify(order_id)
        self.assertEqual(res.status_code, 400, res.data)

        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED
        )
        self.assertIsNone(event.order)
        self.assertEqual(event.detail["razorpay_payment_id"], "pay_TEST0001")
        self.assertEqual(Order.objects.get(pk=order_id).status, "pending")
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_VERIFIED
            ).count(),
            0,
        )

    def test_verify_for_unowned_order_is_recorded_without_fk(self):
        self._checkout()
        self.razorpay_mock()
        res = self._verify(999999)
        self.assertEqual(res.status_code, 404, res.data)

        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_ORDER_NOT_FOUND
        )
        self.assertIsNone(event.order)
        self.assertEqual(event.detail["order_id"], 999999)

    def test_replayed_verify_is_recorded_without_second_success(self):
        order_id = self._checkout()
        self.razorpay_mock()
        self._start_payment(order_id)
        self.assertEqual(self._verify(order_id).status_code, 200)
        res = self._verify(order_id)
        self.assertEqual(res.status_code, 400, res.data)

        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_ALREADY_PROCESSED
        )
        self.assertEqual(event.order_id, order_id)
        self.assertEqual(event.detail["order_status"], "confirmed")
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_VERIFIED
            ).count(),
            1,
        )

    def test_reference_mismatch_verify_is_recorded(self):
        order_id = self._checkout()
        self.razorpay_mock()
        self._start_payment(order_id)
        res = self._verify(order_id, razorpay_order_id="order_OTHER")
        self.assertEqual(res.status_code, 400, res.data)

        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH
        )
        self.assertEqual(event.order_id, order_id)
        self.assertEqual(event.detail["claimed_razorpay_order_id"], "order_OTHER")
        self.assertEqual(Order.objects.get(pk=order_id).status, "pending")

    def test_stock_conflict_verify_is_recorded(self):
        order_id = self._checkout()
        self.razorpay_mock()
        self._start_payment(order_id)
        self.product.refresh_from_db()
        Product.objects.filter(pk=self.product.pk).update(stock=0)
        self.product.variants.update(stock=0)

        res = self._verify(order_id)
        self.assertEqual(res.status_code, 409, res.data)

        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(event.order_id, order_id)
        self.assertEqual(event.detail["requested"], 2)
        self.assertEqual(event.detail["available"], 0)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_coupon_invalidation_between_checkout_and_verify_is_recorded(self):
        coupon = self.make_coupon(discount_value="10")
        order_id = self._checkout(coupon_code="SAVE10")
        self.razorpay_mock()
        self._start_payment(order_id)
        coupon.active = False
        coupon.save(update_fields=["active"])

        res = self._verify(order_id)
        self.assertEqual(res.status_code, 409, res.data)

        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID
        )
        self.assertEqual(event.order_id, order_id)
        self.assertEqual(event.detail["coupon_id"], coupon.pk)
        self.assertEqual(Order.objects.get(pk=order_id).status, "pending")


class AuthTrailTests(ApiTestCase):
    def test_register_writes_registration_event(self):
        self.register_and_verify(username="audited-buyer")
        event = AuditEvent.objects.get(event_type=AuditEvent.EventType.AUTH_REGISTERED)
        self.assertEqual(event.category, AuditEvent.Category.AUTH)
        self.assertEqual(event.actor.username, "audited-buyer")
        self.assertEqual(event.detail["username"], "audited-buyer")

    def test_login_success_and_failure_each_leave_one_event(self):
        self.make_user("buyer")
        res = self.client.post(
            "/api/v1/account/login/",
            {"username": "buyer", "password": "S3cure-Passphrase!"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        ok = AuditEvent.objects.get(event_type=AuditEvent.EventType.AUTH_LOGIN)
        self.assertEqual(ok.actor.username, "buyer")

        res = self.client.post(
            "/api/v1/account/login/",
            {"username": "buyer", "password": "wrong-pass"},
            format="json",
        )
        self.assertEqual(res.status_code, 401)
        res = self.client.post(
            "/api/v1/account/login/", {"username": "buyer"}, format="json"
        )
        self.assertEqual(res.status_code, 400)

        failed = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.AUTH_LOGIN_FAILED
        )
        self.assertEqual(failed.count(), 2)
        for event in failed:
            self.assertEqual(event.detail["username"], "buyer")

    def test_login_with_unknown_username_records_attempt(self):
        res = self.client.post(
            "/api/v1/account/login/",
            {"username": "ghost", "password": "whatever-1A"},
            format="json",
        )
        self.assertEqual(res.status_code, 401)
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.AUTH_LOGIN_FAILED
        )
        self.assertIsNone(event.actor)
        self.assertEqual(event.detail["username"], "ghost")

    @staticmethod
    def _throttle_auth_at_3_per_min():
        # DRF snapshots DEFAULT_THROTTLE_RATES into the throttle class at import, so the rate is pinned on the class.
        return patch.object(
            ScopedRateThrottle,
            "THROTTLE_RATES",
            {
                "auth": "3/min",
                "coupon": "10/min",
                "cart": "60/min",
                "recovery": "5/min",
            },
        )

    def test_throttled_login_writes_no_event(self):
        self.make_user("buyer")
        with self._throttle_auth_at_3_per_min():
            for _ in range(3):
                res = self.client.post(
                    "/api/v1/account/login/",
                    {"username": "buyer", "password": "wrong-pass"},
                    format="json",
                )
                self.assertEqual(res.status_code, 401)
            res = self.client.post(
                "/api/v1/account/login/",
                {"username": "buyer", "password": "wrong-pass"},
                format="json",
            )
            self.assertEqual(res.status_code, 429)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.AUTH_LOGIN_FAILED
            ).count(),
            3,
        )
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.AUTH_LOGIN
            ).exists()
        )

    def test_email_verified_event_written_once(self):
        user = self.register_and_verify(username="verifier")
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.AUTH_EMAIL_VERIFIED
        )
        self.assertEqual(event.actor, user)

        uid, token = extract_link_params(mail.outbox[0].body, "verify-email")
        res = self.client.post(
            "/api/v1/account/verify-email/",
            {"uid": uid, "token": token},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.AUTH_EMAIL_VERIFIED
            ).count(),
            1,
        )

    def test_password_reset_writes_reset_event(self):
        user = self.make_user("resetter")
        res = self.client.post(
            "/api/v1/account/password-reset/",
            {"email": "resetter@example.com"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(mail.outbox), 1)
        uid, token = extract_link_params(mail.outbox[0].body, "reset-password")
        res = self.client.post(
            "/api/v1/account/password-reset/confirm/",
            {"uid": uid, "token": token, "password": "N3w-Passphrase!"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.AUTH_PASSWORD_RESET
        )
        self.assertEqual(event.actor, user)
        self.assertEqual(event.detail["username"], "resetter")
