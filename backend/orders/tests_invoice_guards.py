"""Issued numbers stay issued, and stay consecutive under concurrency."""

import contextlib
import secrets
import threading
import unittest
from datetime import date
from decimal import Decimal
from unittest import mock

from django.core.management import call_command
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.test import TransactionTestCase
from django.utils import timezone

from orders import credit_notes
from orders.invoices import InvoiceUnavailable, create_numbered
from orders.models import CreditNote, Invoice, Order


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


class IssuedCreditNoteMigrationTests(TransactionTestCase):
    def test_reversing_is_refused_once_a_note_has_been_issued(self):
        invoice = create_numbered(
            Invoice, "INV", {"order": bare_order()}, date(2026, 5, 1), data={}
        )
        create_numbered(
            CreditNote,
            "CN",
            {"source_key": "refund:x"},
            date(2026, 5, 1),
            invoice=invoice,
            data={},
        )
        try:
            with self.assertRaisesMessage(IrreversibleError, "credit notes"):
                call_command("migrate", "orders", "0042", verbosity=0)
            self.assertEqual(CreditNote.objects.count(), 1)
        finally:
            call_command("migrate", "orders", verbosity=0)


@unittest.skipUnless(connection.vendor == "postgresql", "needs real row concurrency")
class CreditNoteRaceTests(TransactionTestCase):
    def test_two_refunds_cannot_both_credit_the_same_line(self):
        data = {
            "total": "100.00",
            "tax_total": "0.00",
            "lines": [{"amount": "100.00", "taxable": "100.00", "taxes": []}],
        }
        invoice = create_numbered(
            Invoice, "INV", {"order": bare_order()}, date(2026, 5, 1), data=data
        )
        # Without a lock both threads work out what is left before either writes.
        # The wait stays under the 1s database lock_timeout the loser sits in.
        both = threading.Barrier(2)
        real = credit_notes._snapshot

        def meet(*args):
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(timeout=0.3)
            return real(*args)

        failures = []

        def credit(key):
            reversal = credit_notes._Reversal(
                key, timezone.now(), {}, amount=Decimal("60.00"), tax=Decimal(0)
            )
            try:
                credit_notes._issue(invoice, reversal)
            except InvoiceUnavailable as exc:
                failures.append(exc.message)
            finally:
                connection.close()

        threads = [threading.Thread(target=credit, args=(k,)) for k in ("a", "b")]
        with mock.patch.object(credit_notes, "_snapshot", meet):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertEqual(CreditNote.objects.count(), 1)
        self.assertEqual(failures, ["the refunds add up to more than the invoice"])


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
