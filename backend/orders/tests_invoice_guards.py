"""Issued numbers stay issued, and stay consecutive under concurrency."""

import secrets
import threading
import unittest
from datetime import date

from django.core.management import call_command
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.test import TransactionTestCase

from orders.invoices import create_numbered
from orders.models import Invoice, Order


def bare_order():
    return Order.objects.create(
        guest_email="g@example.com",
        guest_token=secrets.token_urlsafe(32),
        total_amount="1.00",
    )


class IssuedInvoiceMigrationTests(TransactionTestCase):
    def test_reversing_is_refused_once_a_number_has_been_given_out(self):
        create_numbered(
            Invoice, "INV", {"order": bare_order()}, date(2026, 5, 1), data={}
        )
        try:
            with self.assertRaises(IrreversibleError):
                call_command("migrate", "orders", "0041", verbosity=0)
            self.assertEqual(Invoice.objects.count(), 1)
        finally:
            call_command("migrate", "orders", verbosity=0)


@unittest.skipUnless(connection.vendor == "postgresql", "needs real row concurrency")
class InvoiceNumberRaceTests(TransactionTestCase):
    def test_concurrent_issues_get_consecutive_unique_numbers(self):
        orders = [bare_order() for _ in range(8)]
        barrier = threading.Barrier(len(orders))
        failures = []

        def issue(order):
            try:
                barrier.wait(timeout=30)
                create_numbered(
                    Invoice, "INV", {"order": order}, date(2026, 5, 1), data={}
                )
            except Exception as exc:
                failures.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=issue, args=(o,)) for o in orders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(failures, [])
        self.assertEqual(
            sorted(Invoice.objects.values_list("sequence", flat=True)),
            list(range(1, 9)),
        )
