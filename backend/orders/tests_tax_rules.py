"""Tax configuration refusals and refund-tax bounds, with literal oracles."""

import contextlib
import threading
from datetime import date
from decimal import Decimal
from importlib import import_module
from unittest import mock, skipUnless

from django.contrib import admin
from django.contrib.auth.models import User
from django.core import checks
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.db.models.signals import pre_save
from django.test import (
    Client,
    RequestFactory,
    TransactionTestCase,
    override_settings,
    tag,
)

from ops.services import _net_paid_orders, get_stats
from orders.models import Order, OrderTaxLine, ReturnRequest, ReturnRequestLine
from orders.returns import _refund_key, issue_refund_for_return
from orders.tax import refund_tax_portion
from orders.tests_refund_tax import TaxedOrderMixin, add_item, taxes
from orders.tests_refunds import RefundTestBase
from orders.tests_tax import TAX_ON, TaxTestCase, _rule
from tax.models import TaxPolicy
from tax.policy import InvalidTaxInput, TaxNotReconciled
from tax.regimes import get_regime, standard_rule


def _drop_overlap_guard():
    """Reach the state of rows the database guard never saw."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE tax_taxpolicy DROP CONSTRAINT tax_policy_no_overlap"
            )


def _admin_form(code, rows, *, place):
    form = {
        "regime": "IN-GST",
        "code": code,
        "version": "1",
        "currency": "INR",
        "place_of_supply": place,
        "inclusive": "on",
        "rounding_scope": "line",
        "rounding_mode": "half_up",
        "discount_basis": "before_tax",
        "shipping_taxability": "never",
        "price_display": "inclusive",
        "effective_from": "2026-01-01",
        "rates-TOTAL_FORMS": str(len(rows)),
        "rates-INITIAL_FORMS": "0",
        "rates-MIN_NUM_FORMS": "0",
        "rates-MAX_NUM_FORMS": "1000",
    }
    for index, (kind, hsn) in enumerate(rows):
        form.update(
            {
                f"rates-{index}-tax_kind": kind,
                f"rates-{index}-rate": "9",
                f"rates-{index}-tax_code": "standard",
                f"rates-{index}-hsn_code": hsn,
                f"rates-{index}-applies_to": '["merchandise"]',
            }
        )
    return form


def _policy(**values):
    defaults = {
        "regime": "IN-GST",
        "code": "next",
        "version": "1",
        "currency": "INR",
        "effective_from": date(2026, 1, 1),
    }
    return TaxPolicy(**{**defaults, **values})


@TAX_ON
@tag("orders")
class TaxConfigurationTests(TaxTestCase):
    def assert_refused(self, **checkout):
        res = self.checkout(**checkout)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)
        return res

    def test_the_policy_decides_that_tax_is_added_on_top(self):
        self.make_policy(inclusive=False)

        order = self.order()

        self.assertEqual(str(order.total_amount), "1180.00")
        self.assertEqual(str(order.tax_amount), "180.00")

    def test_one_half_of_an_intra_state_rate_is_refused(self):
        self.make_policy(rules=[_rule("cgst")])

        self.assert_refused()

    def test_overlapping_policies_of_one_scope_are_refused(self):
        _drop_overlap_guard()
        self.make_policy(version="1")
        self.make_policy(code="later", version="2", effective_from=date(2026, 3, 1))

        self.assert_refused()

    def test_saving_an_overlapping_policy_is_refused(self):
        first = self.make_policy(effective_to=date(2026, 5, 31))
        clash = TaxPolicy(
            regime="IN-GST",
            code="next",
            version="1",
            currency="INR",
            effective_from=date(2026, 5, 31),
        )

        with self.assertRaises(ValidationError) as caught:
            clash.full_clean()

        self.assertEqual(list(caught.exception.message_dict), ["effective_from"])
        clash.effective_from = date(2026, 6, 1)
        clash.full_clean()
        first.full_clean()

    def test_a_misspelled_state_is_refused_on_the_state_field(self):
        self.make_policy()

        res = self.assert_refused(state="Karnatka")

        self.assertIn("state", res.data["details"])
        self.assertEqual(
            res.data["error"], "Enter a recognised state or union territory."
        )

    def test_state_codes_and_aliases_price(self):
        self.make_policy()

        res = self.checkout(state="Jammu & Kashmir")

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            set(OrderTaxLine.objects.values_list("place_of_supply", flat=True)),
            {"IN-JK"},
        )

    def test_a_coupon_covering_the_total_leaves_no_tax(self):
        self.make_policy(discount_basis="after_tax")
        self.make_coupon(code="ALL", discount_value="100")

        res = self.checkout(coupon_code="ALL")

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get()
        self.assertEqual(
            (str(order.total_amount), str(order.tax_amount)), ("0.00", "0.00")
        )

    def test_the_admin_refuses_to_save_half_a_rate(self):
        self.client.force_authenticate(None)
        self.client.force_login(User.objects.create_superuser("boss", "b@x.com", "p"))
        form = {
            "regime": "IN-GST",
            "code": "half",
            "version": "1",
            "currency": "INR",
            "inclusive": "on",
            "rounding_scope": "line",
            "rounding_mode": "half_up",
            "discount_basis": "before_tax",
            "shipping_taxability": "never",
            "price_display": "inclusive",
            "effective_from": "2026-01-01",
            "rates-TOTAL_FORMS": "1",
            "rates-INITIAL_FORMS": "0",
            "rates-MIN_NUM_FORMS": "0",
            "rates-MAX_NUM_FORMS": "1000",
            "rates-0-tax_kind": "cgst",
            "rates-0-rate": "9",
            "rates-0-tax_code": "standard",
            "rates-0-applies_to": '["merchandise"]',
        }

        res = self.client.post("/admin/tax/taxpolicy/add/", form)

        self.assertContains(res, "add the sgst component")
        self.assertFalse(TaxPolicy.objects.exists())

    def test_the_product_admin_offers_the_tax_keys(self):
        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("boss", "b@x.com", "p")
        model_admin = admin.site._registry[type(self.product)]

        fields = model_admin.get_form(request, self.product).base_fields

        self.assertTrue({"tax_code", "hsn_code"} <= set(fields))


@tag("orders")
class TaxSettingsCheckTests(TaxTestCase):
    def errors(self):
        return [e.msg for e in checks.run_checks() if e.id == "tax.E001"]

    @override_settings(
        TAX_POLICY_ENABLED=True, TAX_DEFAULT_COUNTRY="", TAX_SELLER_JURISDICTION=""
    )
    def test_tax_on_without_a_seller_place_is_an_error(self):
        self.assertEqual(len(self.errors()), 2)

    @override_settings(TAX_POLICY_ENABLED=False, TAX_DEFAULT_COUNTRY="")
    def test_tax_off_needs_nothing(self):
        self.assertEqual(self.errors(), [])

    @override_settings(
        TAX_POLICY_ENABLED=True,
        TAX_REGIME="IN_GST",
        TAX_DEFAULT_COUNTRY="IN",
        TAX_SELLER_JURISDICTION="IN-KA",
    )
    def test_tax_on_with_a_mistyped_regime_is_an_error(self):
        self.assertIn("tax.E002", [e.id for e in checks.run_checks()])


@tag("orders")
class TaxEngineGuardTests(TaxTestCase):
    def test_an_exclusive_regime_policy_makes_every_rule_exclusive(self):
        policy = get_regime("IN-GST").build_policy(
            code="c",
            version="1",
            place_of_supply="IN",
            inclusive=False,
            rules=[standard_rule("igst", Decimal("18"), "IN")],
        )

        self.assertFalse(policy.rules[0].inclusive)

    def test_a_negative_rate_is_refused(self):
        with self.assertRaises(InvalidTaxInput) as caught:
            standard_rule("igst", Decimal("-100"), "IN")

        self.assertEqual(str(caught.exception), "a tax rate cannot be negative")

    def test_padded_places_still_overlap(self):
        self.make_policy(place=" IN-KA ")
        clash = TaxPolicy(
            regime="IN-GST",
            code="next",
            version="1",
            currency="INR",
            place_of_supply="IN-KA",
            effective_from=date(2026, 1, 1),
        )

        with self.assertRaises(ValidationError):
            clash.full_clean()

    def test_both_halves_of_the_merged_union_territory_are_dh(self):
        gst = get_regime("IN-GST")
        for name in ("Dadra and Nagar Haveli", "Daman & Diu", "DD", "DN"):
            self.assertEqual(gst.normalise_region(name), "DH", name)


@tag("orders")
class RefundTaxBoundTests(TaxedOrderMixin, RefundTestBase):
    def mixed_order(self):
        """1118.00 paid: 118.00 carrying 18.00 tax, 1000.00 exempt."""
        order = self.taxed_order(total="1118.00", tax="18.00")
        product = self.make_product(name="P", price="100.00")
        add_item(order, product, subtotal="100.00", tax="18.00")
        exempt = add_item(order, product, subtotal="1000.00", tax="0.00")
        return order, exempt

    def test_no_refund_row_holds_more_tax_than_its_amount_can(self):
        order, exempt = self.mixed_order()
        self.gateway()
        self.assertEqual(self.refund(order, amount="117.00").status_code, 201)
        returned = ReturnRequest.objects.create(
            order=order, reason_code="changed_mind", status="closed"
        )
        ReturnRequestLine.objects.create(
            return_request=returned, order_item=exempt, quantity_returned=1
        )

        issue_refund_for_return(returned, request=self.request_by(self.finance))

        self.assertEqual(taxes(order), ["1.88", "15.96"])
        self.assertEqual(str(get_stats()["revenue"]), "0.84")

        self.assertEqual(self.refund(order, amount="1.00").status_code, 201)

        self.assertEqual(taxes(order), ["1.88", "15.96", "0.16"])
        self.assertEqual(str(get_stats()["revenue"]), "0.00")

    def test_a_small_refund_naming_a_taxed_item_takes_only_what_fits(self):
        order, exempt = self.mixed_order()
        taxed = order.items.exclude(pk=exempt.pk).get()
        returned = ReturnRequest.objects.create(
            order=order, reason_code="changed_mind", status="closed"
        )
        ReturnRequestLine.objects.create(
            return_request=returned, order_item=taxed, quantity_returned=1
        )
        refund = order.refunds.model(
            order=order,
            amount=Decimal("1.00"),
            idempotency_key=_refund_key(returned),
        )

        self.assertEqual(str(refund_tax_portion(order, refund)), "0.16")

    def test_a_later_return_does_not_count_as_prior(self):
        order = self.taxed_order(total="1000.00", tax="0.10")
        product = self.make_product(name="P", price="100.00")
        item = add_item(order, product, subtotal="30.00", tax="0.10", quantity=3)
        returns = []
        for _ in range(2):
            returned = ReturnRequest.objects.create(
                order=order, reason_code="changed_mind", status="closed"
            )
            ReturnRequestLine.objects.create(
                return_request=returned, order_item=item, quantity_returned=1
            )
            returns.append(returned)
        refund = order.refunds.model(
            order=order,
            amount=Decimal("10.00"),
            idempotency_key=_refund_key(returns[0]),
        )

        self.assertEqual(str(refund_tax_portion(order, refund)), "0.03")

    def test_a_stale_full_save_keeps_the_frozen_tax(self):
        order = self.captured_order()
        stale = Order.objects.get(pk=order.pk)
        Order.objects.filter(pk=order.pk).update(
            tax_amount=Decimal("18.00"), tax_inclusive=False
        )

        stale.save()

        order.refresh_from_db()
        self.assertEqual((str(order.tax_amount), order.tax_inclusive), ("18.00", False))

    def test_resettling_a_full_refund_keeps_its_own_tax(self):
        order = self.taxed_order()
        self.gateway()
        self.assertEqual(self.refund(order).status_code, 201)
        refund = order.refunds.get()

        self.assertEqual(str(refund_tax_portion(order, refund)), "180.00")

    def test_the_revenue_aggregate_reads_refunds_once_per_order(self):
        sql = str(_net_paid_orders(Order.objects.all()).query)

        self.assertEqual(sql.count('FROM "orders_refund"'), 1)


@TAX_ON
@tag("orders")
class TaxPolicyGuardTests(TaxTestCase):
    def test_a_place_is_stored_as_checkout_spells_it(self):
        for typed, stored in (
            ("IN-OD", "IN-OR"),
            ("IN-TG", "IN-TS"),
            ("IN-Karnataka", "IN-KA"),
            (" tamil  nadu ", "IN-TN"),
            (" in ", "IN"),
            ("", ""),
        ):
            with self.subTest(typed=typed):
                row = _policy(place_of_supply=typed)
                row.full_clean()
                self.assertEqual(row.place_of_supply, stored)

    def test_a_vat_place_needs_a_country_code(self):
        row = _policy(regime="EU-VAT", place_of_supply=" de ")
        row.full_clean()
        self.assertEqual(row.place_of_supply, "DE")

        for typed in ("Germany", "-BE", "ZZ-Atlantis"):
            with self.subTest(typed=typed), self.assertRaises(ValidationError):
                _policy(regime="EU-VAT", place_of_supply=typed).full_clean()

    def test_an_unknown_place_is_refused(self):
        for typed in ("IN-Karnatka", "US-CA", "IN-", "Narnia"):
            with self.subTest(typed=typed):
                with self.assertRaises(ValidationError) as caught:
                    _policy(place_of_supply=typed).full_clean()
                self.assertEqual(
                    list(caught.exception.message_dict), ["place_of_supply"]
                )

    def test_an_aliased_state_policy_prices_its_state(self):
        self.make_policy(code="country", place="IN")
        state = _policy(code="odisha", place_of_supply="IN-OD")
        state.full_clean()
        state.save()
        for kind in ("cgst", "sgst"):
            state.rates.create(**_rule(kind))

        res = self.checkout(state="Odisha")

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            set(OrderTaxLine.objects.values_list("policy_code", flat=True)),
            {"odisha"},
        )

    def test_the_overlap_check_trims_a_stored_place(self):
        self.make_policy(place=" IN ")

        with self.assertRaises(ValidationError) as caught:
            _policy(place_of_supply="IN").full_clean()

        self.assertEqual(list(caught.exception.message_dict), ["effective_from"])

    def test_igst_beside_cgst_and_sgst_is_refused_at_checkout(self):
        self.make_policy(rules=[_rule("cgst"), _rule("sgst"), _rule("igst", "18")])

        res = self.checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_the_admin_refuses_stacked_components(self):
        boss = User.objects.create_superuser("boss", "b@x.com", "pw-123456!")
        client = Client()
        client.force_login(boss)
        intra = [("cgst", ""), ("sgst", "")]
        apart = [("igst", "33"), ("cgst", "44"), ("sgst", "44")]
        for label, place, rows, saved in (
            ("generic", "IN", [*intra, ("igst", "")], False),
            ("keyed", "IN", [*intra, ("igst", "33")], False),
            ("union", "IN", [*intra, ("utgst", "")], False),
            ("apart", "IN", apart, True),
        ):
            with self.subTest(label=label):
                res = client.post(
                    "/admin/tax/taxpolicy/add/",
                    _admin_form(label, rows, place=place),
                )
                self.assertEqual(res.status_code, 302 if saved else 200)
                self.assertEqual(TaxPolicy.objects.filter(code=label).exists(), saved)
                if not saved:
                    self.assertContains(res, "charge the same tax twice")

    def test_checkout_rolls_back_a_snapshot_that_does_not_reconcile(self):
        self.make_policy()
        write = OrderTaxLine.objects.bulk_create

        with mock.patch.object(
            OrderTaxLine.objects, "bulk_create", lambda rows: write(rows[:-1])
        ):
            with self.assertRaises(TaxNotReconciled):
                self.checkout()

        self.assertEqual(Order.objects.count(), 0)

    def test_a_currency_is_stored_as_checkout_spells_it(self):
        boss = User.objects.create_superuser("boss", "b@x.com", "pw-123456!")
        client = Client()
        client.force_login(boss)
        form = _admin_form("lower", [("cgst", ""), ("sgst", "")], place="IN")

        res = client.post("/admin/tax/taxpolicy/add/", {**form, "currency": "inr"})

        self.assertEqual(res.status_code, 302)
        self.assertEqual(TaxPolicy.objects.get().currency, "INR")
        self.assertEqual(self.checkout().status_code, 201)

    def test_a_currency_checkout_cannot_charge_is_refused(self):
        for typed in ("JPY", "KWD", "XXX", "RS", "R$1"):
            with self.subTest(typed=typed):
                with self.assertRaises(ValidationError) as caught:
                    _policy(currency=typed).full_clean()
                self.assertEqual(list(caught.exception.message_dict), ["currency"])

    def test_a_stored_blank_variant_is_a_form_error_in_the_admin(self):
        boss = User.objects.create_superuser("boss", "b@x.com", "pw-123456!")
        client = Client()
        client.force_login(boss)
        for stored in ("IN\t", "IN\n", "\u00a0in", "IN\u3000"):
            with self.subTest(stored=stored):
                TaxPolicy.objects.all().delete()
                _policy(code="legacy", place_of_supply=stored).save()

                res = client.post(
                    "/admin/tax/taxpolicy/add/",
                    _admin_form("new", [("igst", "")], place="IN"),
                )

                self.assertContains(res, "end that policy before this one starts")
                self.assertEqual(TaxPolicy.objects.count(), 1)


@skipUnless(connection.vendor == "postgresql", "exclusion constraint")
@tag("orders")
class TaxPolicyOverlapConstraintTests(TaxTestCase):
    def assert_database_refuses(self, **values):
        with self.assertRaises(IntegrityError), transaction.atomic():
            _policy(code="second", **values).save()

    def test_the_last_day_is_part_of_the_window(self):
        _policy(place_of_supply="IN", effective_to=date(2026, 3, 1)).save()

        self.assert_database_refuses(
            place_of_supply="IN", effective_from=date(2026, 3, 1)
        )

    def test_the_next_day_is_free(self):
        _policy(place_of_supply="IN", effective_to=date(2026, 3, 1)).save()

        _policy(
            code="second", place_of_supply="IN", effective_from=date(2026, 3, 2)
        ).save()

    def test_case_and_every_blank_checkout_strips_are_one_place(self):
        _policy(place_of_supply="IN", currency="INR").save()
        blanks = [chr(c) for c in range(0x110000) if chr(c).isspace()]
        for blank in blanks:
            with self.subTest(blank=ascii(blank)):
                self.assert_database_refuses(place_of_supply=f"{blank}in{blank}")
        self.assert_database_refuses(place_of_supply="IN", currency="inr")

    def test_the_guard_needs_no_extension(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'btree_gist'")
            self.assertIsNone(cursor.fetchone())


@skipUnless(connection.vendor == "postgresql", "exclusion constraint")
@tag("orders")
class TaxPolicyOverlapMigrationTests(TaxTestCase):
    def test_stored_overlaps_stop_the_migration_and_are_kept(self):
        guard = import_module("tax.migrations.0002_policy_overlap_guard")
        _drop_overlap_guard()
        first = _policy(code="a", place_of_supply="IN")
        second = _policy(
            code="b", place_of_supply="in\t", effective_from=date(2026, 3, 1)
        )
        TaxPolicy.objects.bulk_create([first, second])

        with connection.schema_editor() as editor:
            with self.assertRaisesMessage(
                RuntimeError, f"#{first.pk} a/1 and #{second.pk} b/1"
            ):
                guard.add_guard(None, editor)
        self.assertEqual(TaxPolicy.objects.count(), 2)

        first.effective_to = date(2026, 2, 28)
        first.save()
        with connection.schema_editor() as editor:
            guard.add_guard(None, editor)
        with self.assertRaises(IntegrityError), transaction.atomic():
            _policy(code="c", place_of_supply="IN").save()

    def test_windows_sharing_one_day_stop_the_migration(self):
        guard = import_module("tax.migrations.0002_policy_overlap_guard")
        _drop_overlap_guard()
        TaxPolicy.objects.bulk_create(
            [
                _policy(code="a", effective_to=date(2026, 3, 1)),
                _policy(code="b", effective_from=date(2026, 3, 1)),
            ]
        )

        with connection.schema_editor() as editor:
            with self.assertRaisesMessage(RuntimeError, "Overlapping tax policies"):
                guard.add_guard(None, editor)


@skipUnless(connection.vendor == "postgresql", "real row and advisory locks")
@tag("orders")
class ConcurrentTaxPolicySaveTests(TransactionTestCase):
    def race(self, save):
        results = [None, None]

        def run(index):
            try:
                results[index] = save(index)
            except Exception as exc:
                results[index] = exc
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        return results

    def test_the_second_admin_save_gets_a_form_error(self):
        boss = User.objects.create_superuser("boss", "b@x.com", "pw-123456!")
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(boss)
        # Both writers past validation meet here; a serialised one never arrives.
        both_validated = threading.Barrier(2)

        def pause(**kwargs):
            # Shorter than the admin request's lock_timeout.
            with contextlib.suppress(threading.BrokenBarrierError):
                both_validated.wait(timeout=0.5)

        pre_save.connect(pause, sender=TaxPolicy)
        self.addCleanup(pre_save.disconnect, pause, sender=TaxPolicy)

        results = self.race(
            lambda i: clients[i].post(
                "/admin/tax/taxpolicy/add/",
                _admin_form(f"c{i}", [("igst", "")], place="IN"),
            )
        )

        self.assertEqual(sorted(r.status_code for r in results), [200, 302])
        refused = next(r for r in results if r.status_code == 200)
        self.assertContains(refused, "end that policy before this one starts")
        self.assertEqual(TaxPolicy.objects.count(), 1)

    def test_the_database_refuses_concurrent_unvalidated_writes(self):
        first_written = threading.Event()
        both_written = threading.Barrier(2)

        def save(index):
            if index:
                first_written.wait(timeout=30)
            with transaction.atomic():
                _policy(code=f"c{index}", place_of_supply="IN").save()
                first_written.set()
                # Times out while the second write is blocked behind the first.
                with contextlib.suppress(threading.BrokenBarrierError):
                    both_written.wait(timeout=0.3)

        results = self.race(save)

        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], IntegrityError)
        self.assertEqual(TaxPolicy.objects.count(), 1)
