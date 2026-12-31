"""The refund limits of a staff API key hold, however its requests arrive."""

import itertools
import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock, skipUnless

import razorpay
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from accounts.api_keys import revoke_key
from accounts.models import ApiKey
from accounts.tests_api_keys import key_client, make_key, staff_user
from common.models import AuditEvent
from common.testing import ApiSettings, ApiTestCase
from orders.models import Order, Refund
from orders.refunds import admission, gateway, key_limits


def paid_order(user, number=1, total="1000.00", **fields):
    return Order.objects.create(
        user=user,
        status="confirmed",
        payment_status="captured",
        total_amount=Decimal(total),
        razorpay_payment_id=f"pay_K{number}",
        **fields,
    )


def refund(client, order, amount="10.00", name="r1", reason="damaged"):
    body = {"reason": reason}
    if amount is not None:
        body["amount"] = amount
    return client.post(
        f"/api/v1/admin/orders/{order.pk}/refund/",
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=name,
    )


class Gateway:
    """Every refund the provider was asked for."""

    def start(self, case):
        numbers = itertools.count(1)
        patcher = mock.patch.object(razorpay, "Client")
        client = patcher.start().return_value
        client.payment.fetch_multiple_refund.return_value = {"items": []}
        self.create = client.refund.create
        self.create.side_effect = lambda *a, **k: {
            "id": f"rfnd_K{next(numbers)}",
            "status": "processed",
        }
        case.addCleanup(patcher.stop)
        return self


class KeyRefundTests(ApiTestCase):
    def setUp(self):
        self.gateway = Gateway().start(self)
        self.user = staff_user()
        self.key, secret = make_key(
            self.user,
            scopes=["refunds.create"],
            refund_limit=Decimal("100.00"),
            refund_daily_limit=Decimal("150.00"),
        )
        self.api = key_client(secret)
        self.order = paid_order(self.user)

    def codes(self, *amounts):
        return [
            refund(self.api, self.order, amount, f"n{n}").status_code
            for n, amount in enumerate(amounts)
        ]

    def test_a_refund_names_the_key_that_made_it(self):
        self.assertEqual(refund(self.api, self.order).status_code, 201)
        row = Refund.objects.get()
        self.assertEqual((row.api_key, row.actor), (self.key, self.user))

    def test_the_amount_must_be_named(self):
        self.assertEqual(refund(self.api, self.order, None).status_code, 400)
        self.assertFalse(Refund.objects.exists())
        self.gateway.create.assert_not_called()

    def test_the_limit_per_refund(self):
        over = refund(self.api, self.order, "100.01")
        self.assertEqual(over.status_code, 400)
        self.assertIn("100.00 INR per refund", over.json()["error"])
        self.gateway.create.assert_not_called()
        self.assertFalse(Refund.objects.exists())
        event = AuditEvent.objects.get(event_type="auth.api_key_refused")
        self.assertEqual(event.detail["reason"], "refund_limit")
        self.assertEqual(refund(self.api, self.order, "100.00").status_code, 201)

    def test_the_daily_limit_spans_orders_and_is_exact(self):
        self.assertEqual(
            self.codes("100.00", "50.01", "50.00", "0.01"), [201, 409, 201, 409]
        )
        other = paid_order(self.user, 2)
        self.assertEqual(refund(self.api, other, "0.01").status_code, 409)
        self.assertEqual(self.gateway.create.call_count, 2)

    def test_the_limit_is_the_keys_and_not_the_persons(self):
        self.codes("100.00", "50.00")
        self.api_login(self.user.username)
        self.assertEqual(refund(self.client, self.order, "200.00").status_code, 201)
        self.assertEqual(refund(self.client, self.order, None, "all").status_code, 201)
        _, secret = make_key(self.user, "second", scopes=["refunds.create"])
        other = paid_order(self.user, 2)
        self.assertEqual(refund(key_client(secret), other).status_code, 201)

    def test_the_day_rolls(self):
        self.codes("100.00", "50.00")
        self.assertEqual(refund(self.api, self.order).status_code, 409)
        Refund.objects.filter(amount=Decimal("50.00")).update(
            updated_at=timezone.now() - timedelta(hours=23, minutes=59)
        )
        self.assertEqual(refund(self.api, self.order).status_code, 409)
        Refund.objects.filter(amount=Decimal("50.00")).update(
            updated_at=timezone.now() - timedelta(hours=24, seconds=1)
        )
        self.assertEqual(refund(self.api, self.order, "50.00", "y").status_code, 201)
        self.assertEqual(refund(self.api, self.order, "0.01", "x").status_code, 409)

    def test_what_counts_against_the_day(self):
        code = Refund.FailureCode
        now = timezone.now()
        other = paid_order(self.user, 2)
        for status, failure, absent, counted in [
            (Refund.Status.PENDING, None, None, True),
            (Refund.Status.PROCESSED, None, None, True),
            (Refund.Status.FAILED, code.RECONCILE_REQUIRED, None, True),
            (Refund.Status.FAILED, code.SETTLE_OVERDRAWN, None, True),
            (Refund.Status.FAILED, code.RECONCILE_REQUIRED, now, False),
            (Refund.Status.FAILED, code.PROVIDER_REFUSED, None, False),
            (Refund.Status.FAILED, code.RESERVATION_EXPIRED, None, False),
        ]:
            Refund.objects.all().delete()
            Refund.objects.create(
                order=other,
                amount=Decimal("100.00"),
                reason="r",
                kind=Refund.Kind.PARTIAL,
                status=status,
                failure_code=failure,
                reconciled_absent_at=absent,
                api_key=self.key,
            )
            with self.subTest(status=status, failure=failure, absent=absent):
                self.assertEqual(
                    refund(self.api, self.order, "50.01").status_code,
                    409 if counted else 201,
                )

    def test_a_refused_refund_gives_its_money_back_and_its_retry_counts_once(self):
        works = self.gateway.create.side_effect
        self.gateway.create.side_effect = razorpay.errors.BadRequestError("no")
        self.assertEqual(refund(self.api, self.order, "100.00").status_code, 409)
        self.gateway.create.side_effect = works
        self.assertEqual(refund(self.api, self.order, "100.00").status_code, 201)
        self.assertEqual(refund(self.api, self.order, "50.00", "b").status_code, 201)
        self.assertEqual(refund(self.api, self.order, "0.01", "c").status_code, 409)

    def test_a_key_that_retries_someone_elses_refused_refund_pays_for_it(self):
        works = self.gateway.create.side_effect
        self.gateway.create.side_effect = razorpay.errors.BadRequestError("no")
        self.api_login(self.user.username)
        refused = refund(self.client, self.order, "100.00", "shared")
        self.assertEqual(refused.status_code, 409)
        self.gateway.create.side_effect = works

        retried = refund(self.api, self.order, "100.00", "shared")

        self.assertEqual(retried.status_code, 201)
        self.assertEqual(Refund.objects.get().api_key, self.key)
        self.assertEqual(refund(self.api, self.order, "50.01").status_code, 409)

    def test_a_retry_of_its_own_unresolved_refund_is_not_counted_twice(self):
        works = self.gateway.create.side_effect
        self.gateway.create.side_effect = razorpay.errors.ServerError("lost")
        self.assertEqual(refund(self.api, self.order, "100.00").status_code, 502)
        Refund.objects.update(reserved_until=timezone.now() - timedelta(seconds=1))
        call_command("sweep_refund_reservations", stdout=StringIO())
        self.assertEqual(
            Refund.objects.get().failure_code, Refund.FailureCode.RECONCILE_REQUIRED
        )
        self.gateway.create.side_effect = works

        with mock.patch.object(gateway, "fetch_refund", return_value=None):
            retried = refund(self.api, self.order, "100.00")

        self.assertEqual(retried.status_code, 201, retried.content)

    def test_a_retry_of_a_settled_refund_spends_nothing(self):
        codes = [refund(self.api, self.order, "100.00").status_code for _ in range(3)]
        self.assertEqual(codes, [201, 200, 200])
        self.assertEqual(self.gateway.create.call_count, 1)

    def test_the_same_name_with_another_amount_or_reason_is_refused(self):
        refund(self.api, self.order)
        self.assertEqual(refund(self.api, self.order, "11.00").status_code, 409)
        changed = refund(self.api, self.order, reason="other")
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(self.gateway.create.call_count, 1)

    def test_another_currency_is_refused(self):
        order = paid_order(self.user, 2, currency="USD")
        answer = refund(self.api, order)
        self.assertEqual(answer.status_code, 400)
        self.assertIn("INR, not USD", answer.json()["error"])

    def test_a_key_that_lost_its_limits_cannot_refund(self):
        for field in ("refund_limit", "refund_daily_limit"):
            with self.subTest(field):
                ApiKey.objects.update(
                    **{
                        "refund_limit": Decimal("100.00"),
                        "refund_daily_limit": Decimal("150.00"),
                        field: None,
                    }
                )
                self.assertEqual(refund(self.api, self.order).status_code, 409)
        self.gateway.create.assert_not_called()

    def test_a_key_revoked_after_it_signed_in_moves_no_money(self):
        lock = key_limits.lock_acting_key

        def revoke_first(request, amount):
            revoke_key(self.key, None)
            return lock(request, amount)

        with mock.patch.object(admission, "lock_acting_key", revoke_first):
            self.assertEqual(refund(self.api, self.order).status_code, 409)
        self.gateway.create.assert_not_called()


@skipUnless(connection.vendor == "postgresql", "needs real row locks")
@ApiSettings
class KeyRefundRaceTests(TransactionTestCase):
    def test_the_daily_limit_holds_when_refunds_arrive_together(self):
        """Different orders, so the order lock does not serialise them."""
        gateway = Gateway().start(self)
        user = staff_user()
        _, secret = make_key(
            user,
            scopes=["refunds.create"],
            refund_limit=Decimal("40.00"),
            refund_daily_limit=Decimal("100.00"),
        )
        orders = [paid_order(user, n) for n in range(6)]
        barrier = threading.Barrier(len(orders))
        codes = []

        def run(order):
            try:
                barrier.wait(timeout=10)
                codes.append(refund(key_client(secret), order, "40.00").status_code)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(order,)) for order in orders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(sorted(codes), [201, 201, 409, 409, 409, 409])
        self.assertEqual(gateway.create.call_count, 2)
