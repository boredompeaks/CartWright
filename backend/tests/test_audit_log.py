import json
import re
from datetime import timedelta
from unittest import mock

from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from common import models as common_models
from common.models import AuditEvent
from common.roles import (
    CAPABILITY_ROLES,
    ROLE_ADMIN,
    ROLE_CATALOGUE,
    ROLE_SUPERADMIN,
    ROLE_SUPPORT,
    STAFF_ROLES,
)
from common.testing import ApiTestCase
from products.models import Product

TEST_PASSWORD = "S3cure-Passphrase!"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def write_payload(name):
    # Variant authority: price/stock/size live on the variant, never on the
    # product. The variant name matches the fixture's "Default" row so a PUT
    # reconciles it in place at an unchanged stock (no inventory.adjust gate).
    return {
        "name": name,
        "description": "Created through the gated API.",
        "category": "Floral",
        "variants": [
            {"name": "Default", "price": "10.00", "stock": 10},
        ],
    }


@tag("e2e")
class ApiPrivilegedActionLoggingTests(ApiTestCase):
    def setUp(self):
        self.writer = make_role_user(ROLE_CATALOGUE, "scribe")
        self.client = self.fresh_client()
        self.api_login("scribe", client=self.client)

    def test_create_logs_addition_naming_the_actor(self):
        res = self.client.post(
            "/api/v1/store/products/", write_payload("Audit Rose"), format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        product = Product.objects.get(name="Audit Rose")
        entry = LogEntry.objects.get(change_message="Created via API.")
        self.assertEqual(entry.user, self.writer)
        self.assertEqual(entry.action_flag, ADDITION)
        self.assertEqual(entry.object_repr, "Audit Rose")
        self.assertEqual(str(entry.object_id), str(product.pk))
        self.assertEqual(entry.content_type, ContentType.objects.get_for_model(Product))

    def test_patch_and_put_each_log_a_change(self):
        product = self.make_product(name="Edit Rose")
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "11.00"}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        res = self.client.put(
            f"/api/v1/store/products/{product.slug}/",
            write_payload("Edit Rose"),
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        updates = LogEntry.objects.filter(change_message="Updated via API.")
        self.assertEqual(updates.count(), 2)
        for entry in updates:
            self.assertEqual(entry.user, self.writer)
            self.assertEqual(entry.action_flag, CHANGE)
            self.assertEqual(entry.object_repr, "Edit Rose")
            self.assertEqual(str(entry.object_id), str(product.pk))

    def test_delete_logs_deletion_that_outlives_the_row(self):
        product = self.make_product(name="Doomed Rose")
        res = self.client.delete(f"/api/v1/store/products/{product.slug}/")
        self.assertEqual(res.status_code, 204)
        entry = LogEntry.objects.get(change_message="Deleted via API.")
        self.assertEqual(entry.user, self.writer)
        self.assertEqual(entry.action_flag, DELETION)
        self.assertEqual(entry.object_repr, "Doomed Rose")
        self.assertEqual(str(entry.object_id), str(product.pk))
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())

    def test_denied_and_invalid_attempts_log_nothing(self):
        make_role_user(ROLE_SUPPORT, "blocked-scribe")
        support_client = self.fresh_client()
        self.api_login("blocked-scribe", client=support_client)
        res = support_client.post(
            "/api/v1/store/products/", write_payload("Blocked"), format="json"
        )
        self.assertEqual(res.status_code, 403, res.data)
        res = self.fresh_client().post(
            "/api/v1/store/products/", write_payload("Sneak"), format="json"
        )
        self.assertEqual(res.status_code, 403, res.data)
        res = self.client.post("/api/v1/store/products/", {"name": ""}, format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(LogEntry.objects.count(), 0)
        self.assertFalse(Product.objects.exists())


@tag("e2e")
class AuditLogRouteTests(ApiTestCase):
    def setUp(self):
        self.admin_user = make_role_user(ROLE_ADMIN, "chief")

    def test_anonymous_is_redirected_to_admin_login(self):
        res = self.client.get("/admin/audit-log/")
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.url.startswith("/admin/login/"))

    def test_every_role_without_staff_manage_is_403(self):
        non_grantees = [
            r for r in STAFF_ROLES if r not in CAPABILITY_ROLES["staff.manage"]
        ]
        self.assertNotIn(ROLE_ADMIN, non_grantees)
        self.assertNotIn(ROLE_SUPERADMIN, non_grantees)
        for role in non_grantees:
            with self.subTest(role=role):
                viewer = make_role_user(role, f"viewer-{role}")
                self.client.force_login(viewer)
                res = self.client.get("/admin/audit-log/")
                self.assertEqual(res.status_code, 403)

    def test_admin_role_reads_api_audit_event_entries(self):
        # The product write records both a LogEntry and an AuditEvent; the
        # page now reads the AuditEvent ledger, so its mapped fields appear
        # and the LogEntry-only change message does not.
        make_role_user(ROLE_CATALOGUE, "route-scribe")
        api_client = self.fresh_client()
        self.api_login("route-scribe", client=api_client)
        res = api_client.post(
            "/api/v1/store/products/", write_payload("Trail Rose"), format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.client.force_login(self.admin_user)
        page = self.client.get("/admin/audit-log/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Trail Rose")
        self.assertContains(page, "Catalogue item created")
        self.assertContains(page, "scribe")
        self.assertNotContains(page, "Created via API.")

    def test_superuser_bypass_reads_an_empty_trail(self):
        User.objects.create_superuser("root", "root@example.com", TEST_PASSWORD)
        self.client.force_login(User.objects.get(username="root"))
        page = self.client.get("/admin/audit-log/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "No audit entries yet.")

    def test_logentry_only_rows_no_longer_appear(self):
        # Clean swap, not a union: a LogEntry with no AuditEvent counterpart
        # (admin-chrome JSON change message included) is absent from the page.
        LogEntry.objects.log_actions(
            self.admin_user.pk,
            [self.admin_user],
            CHANGE,
            change_message=json.dumps([{"changed": {"fields": ["first_name"]}}]),
        )
        self.client.force_login(self.admin_user)
        page = self.client.get("/admin/audit-log/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["entries"].paginator.count, 0)
        self.assertContains(page, "No audit entries yet.")
        self.assertNotContains(page, "Changed first_name.")
        self.assertNotContains(page, '["changed"')

    def test_non_staff_authenticated_user_is_403(self):
        customer = User.objects.create_user(
            username="plain-customer",
            email="plain-customer@example.com",
            password=TEST_PASSWORD,
        )
        self.assertFalse(customer.is_staff)
        self.client.force_login(customer)
        res = self.client.get("/admin/audit-log/")
        self.assertEqual(res.status_code, 403)

    def test_pagination_serves_every_entry(self):
        events = [
            AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_UPDATED,
                actor=self.admin_user,
                detail={"object_repr": f"Row {i}"},
            )
            for i in range(55)
        ]
        self.client.force_login(self.admin_user)
        first = self.client.get("/admin/audit-log/")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context["entries"].paginator.count, 55)
        self.assertEqual(first.context["entries"].number, 1)
        self.assertEqual(
            [e.pk for e in first.context["entries"]],
            [e.pk for e in reversed(events)][:50],
        )
        second = self.client.get("/admin/audit-log/?page=2")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.context["entries"].number, 2)
        self.assertEqual(
            [e.pk for e in second.context["entries"]],
            [e.pk for e in reversed(events)][50:],
        )


@tag("e2e")
class AuditEventAuditLogReadTests(ApiTestCase):
    """Pins for the AuditEvent-backed audit-log reader (the #61 read swap)."""

    def setUp(self):
        self.admin_user = make_role_user(ROLE_ADMIN, "chief")
        self.client.force_login(self.admin_user)

    def _record_at(self, when, event_type, actor, detail=None):
        # auto_now_add reads timezone.now(); pinning it stamps one exact
        # instant (append-only rows cannot be backdated afterwards).
        with mock.patch.object(timezone, "now", return_value=when):
            return AuditEvent.record(event_type, actor=actor, detail=detail or {})

    def _page_pks(self, query=""):
        page = self.client.get(f"/admin/audit-log/{query}")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["title"], "Audit log")
        return page, [e.pk for e in page.context["entries"]]

    def test_recorded_event_appears_with_mapped_fields(self):
        actor = make_role_user(ROLE_CATALOGUE, "ledger-scribe")
        with mock.patch.object(
            common_models, "current_request_id", return_value="req-g61-marker"
        ):
            event = AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_CREATED,
                actor=actor,
                detail={"object_repr": "Ledger Rose", "action": "created"},
            )
        page, pks = self._page_pks()
        self.assertEqual(pks, [event.pk])
        self.assertIsInstance(page.context["entries"][0], AuditEvent)
        self.assertContains(page, "ledger-scribe")
        self.assertContains(page, "Catalogue item created")
        self.assertContains(page, "Catalogue")
        self.assertContains(page, "Ledger Rose")
        self.assertContains(page, "req-g61-marker")

    def test_actor_filter_narrows_to_exact_username(self):
        alice = make_role_user(ROLE_CATALOGUE, "filter-alice")
        bob = make_role_user(ROLE_CATALOGUE, "filter-bob")
        alice_event = AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=alice,
            detail={"object_repr": "Alice Rose"},
        )
        AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=bob,
            detail={"object_repr": "Bob Rose"},
        )
        page, pks = self._page_pks("?actor=filter-alice")
        self.assertEqual(pks, [alice_event.pk])
        self.assertContains(page, "Alice Rose")
        self.assertNotContains(page, "Bob Rose")

    def test_type_filter_narrows_to_exact_event_type(self):
        created = AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=self.admin_user,
            detail={"object_repr": "Created Rose"},
        )
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            actor=self.admin_user,
            detail={"object_repr": "Paid Rose"},
        )
        page, pks = self._page_pks("?type=catalogue.created")
        self.assertEqual(pks, [created.pk])
        self.assertContains(page, "Created Rose")
        self.assertNotContains(page, "Paid Rose")

    def test_date_filter_narrows_to_created_day(self):
        yesterday = (timezone.now() - timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        old_event = self._record_at(
            yesterday, AuditEvent.EventType.CATALOGUE_CREATED, self.admin_user
        )
        today_event = AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED, actor=self.admin_user
        )
        today = timezone.now().date().isoformat()
        _, today_pks = self._page_pks(f"?date={today}")
        self.assertEqual(today_pks, [today_event.pk])
        _, yesterday_pks = self._page_pks(f"?date={yesterday.date().isoformat()}")
        self.assertEqual(yesterday_pks, [old_event.pk])

    def test_an_unusable_query_lists_nothing_and_says_why(self):
        AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=self.admin_user,
            detail={"object_repr": "Hidden Rose"},
        )
        cases = (
            ("date=not-a-date", "not-a-date", "YYYY-MM-DD"),
            ("date=2026-02-30", "2026-02-30", "YYYY-MM-DD"),
            ("date=%3Cb%3Ex", "&lt;b&gt;x", "YYYY-MM-DD"),
            ("dat=2026-01-01", "dat", "is not a filter"),
            ("type=catalogue.created&user=bob", "user", "is not a filter"),
            ("actor=a%00b", "actor", "NUL byte"),
            ("type=%00", "type", "NUL byte"),
        )
        for query, named, hint in cases:
            with self.subTest(query=query):
                page = self.client.get(f"/admin/audit-log/?{query}")
                self.assertContains(page, named, status_code=400)
                self.assertContains(page, hint, status_code=400)
                self.assertContains(page, "No entries are shown", status_code=400)
                self.assertNotContains(page, "Hidden Rose", status_code=400)
                self.assertNotContains(page, "<b>x", status_code=400)
                self.assertEqual(list(page.context["entries"]), [])

    def test_a_filter_matching_nothing_is_not_reported_as_an_empty_log(self):
        AuditEvent.record(AuditEvent.EventType.CATALOGUE_CREATED, actor=self.admin_user)
        for query in ("?actor=nobody", "?type=no.such.event"):
            with self.subTest(query=query):
                page, pks = self._page_pks(query)
                self.assertEqual(pks, [])
                self.assertContains(page, "No entries match these filters.")
                self.assertNotContains(page, "No audit entries yet.")

    def test_ordering_is_newest_first_with_id_tiebreak(self):
        when = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
        events = [
            self._record_at(
                when, AuditEvent.EventType.CATALOGUE_CREATED, self.admin_user
            )
            for _ in range(3)
        ]
        # Prove the tie is real: identical created_at, so only -id orders them.
        self.assertEqual(len({e.created_at for e in events}), 1)
        # PR196-delta1: planner can satisfy a bare -created_at from the DESC
        # index, so pin the view's compiled ORDER BY, not just returned rows.
        with CaptureQueriesContext(connection) as captured:
            _, pks = self._page_pks()
        self.assertEqual(pks, [e.pk for e in reversed(events)])
        order_clauses = [
            q["sql"].split("ORDER BY", 1)[1]
            for q in captured.captured_queries
            if "common_auditevent" in q["sql"] and "ORDER BY" in q["sql"]
        ]
        self.assertTrue(order_clauses)
        clause = order_clauses[0]
        self.assertIn('"common_auditevent"."created_at" DESC', clause)
        self.assertIn('"common_auditevent"."id" DESC', clause)
        self.assertLess(
            clause.index('"common_auditevent"."created_at" DESC'),
            clause.index('"common_auditevent"."id" DESC'),
        )

    def test_meta_index_matches_audit_page_ordering(self):
        # Schema contract for ops.views.audit_log's order_by("-created_at", "-id").
        indexes = {tuple(idx.fields): idx.name for idx in AuditEvent._meta.indexes}
        self.assertEqual(
            indexes.get(("-created_at", "-id")), "auditevent_created_id_idx"
        )

    def test_ordering_across_created_ties_and_instants(self):
        noon = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
        earlier = noon - timedelta(hours=1)
        old_first = self._record_at(
            earlier, AuditEvent.EventType.CATALOGUE_CREATED, self.admin_user
        )
        old_second = self._record_at(
            earlier, AuditEvent.EventType.CATALOGUE_CREATED, self.admin_user
        )
        new_first = self._record_at(
            noon, AuditEvent.EventType.CATALOGUE_CREATED, self.admin_user
        )
        new_second = self._record_at(
            noon, AuditEvent.EventType.CATALOGUE_CREATED, self.admin_user
        )
        _, pks = self._page_pks()
        self.assertEqual(
            pks, [new_second.pk, new_first.pk, old_second.pk, old_first.pk]
        )

    def test_logentry_only_rows_excluded_while_auditevent_shown(self):
        # Functional pin for the documented decision (#186): AuditEvent is the
        # sole source; LogEntry-only rows are a separate ledger, not shown.
        event = AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=self.admin_user,
            detail={"object_repr": "DecisionRose"},
        )
        LogEntry.objects.log_actions(
            self.admin_user.pk,
            [self.admin_user],
            CHANGE,
            change_message=json.dumps(
                [{"changed": {"fields": ["LogEntryOnlyMarker186"]}}]
            ),
        )
        page, pks = self._page_pks()
        self.assertEqual(pks, [event.pk])
        self.assertEqual(page.context["entries"].paginator.count, 1)
        self.assertContains(page, "DecisionRose")
        self.assertNotContains(page, "LogEntryOnlyMarker186")

    def test_actor_is_fetched_with_the_page(self):
        AuditEvent.record(AuditEvent.EventType.CATALOGUE_CREATED, actor=self.admin_user)
        with CaptureQueriesContext(connection) as captured:
            page = self.client.get("/admin/audit-log/")
        self.assertEqual(page.status_code, 200)
        joins = [
            q["sql"]
            for q in captured.captured_queries
            if "common_auditevent" in q["sql"] and "auth_user" in q["sql"]
        ]
        self.assertEqual(len(joins), 1)
        order_joins = [
            q["sql"]
            for q in captured.captured_queries
            if "common_auditevent" in q["sql"] and "orders_order" in q["sql"]
        ]
        self.assertEqual(order_joins, [])

    def test_pagination_links_preserve_active_filters(self):
        catalogue = [
            AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_CREATED,
                actor=self.admin_user,
                detail={"object_repr": f"Cat{i}"},
            )
            for i in range(55)
        ]
        for i in range(3):
            AuditEvent.record(
                AuditEvent.EventType.ORDER_PAID,
                actor=self.admin_user,
                detail={"object_repr": f"Paid{i}"},
            )
        first, first_pks = self._page_pks("?type=catalogue.created")
        self.assertEqual(first_pks, [e.pk for e in reversed(catalogue)][:50])
        self.assertContains(first, "?type=catalogue.created&page=2")
        second, second_pks = self._page_pks("?type=catalogue.created&page=2")
        self.assertEqual(second_pks, [e.pk for e in reversed(catalogue)][50:])
        self.assertNotContains(second, "Paid0")
        self.assertContains(second, "?type=catalogue.created&page=1")

    def test_guest_order_email_never_reaches_the_page(self):
        from decimal import Decimal

        from orders.models import Order

        guest_order = Order.objects.create(
            user=None,
            guest_email="guest-secret@example.com",
            guest_token="g61-guest-token",
            full_name="Guest",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="pending",
            total_amount=Decimal("10.00"),
        )
        AuditEvent.record(
            AuditEvent.EventType.ORDER_CREATED,
            actor=self.admin_user,
            order=guest_order,
        )
        page, _ = self._page_pks()
        self.assertNotContains(page, "guest-secret@example.com")
        self.assertContains(page, f"Order #{guest_order.pk}")

    def test_data_row_has_five_cells_with_object_in_fourth(self):
        # PR177-delta1: object is its own <td> (column 4); details is column 5.
        AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=self.admin_user,
            detail={"object_repr": "ColumnObject", "marker": "detail-marker"},
        )
        page, _ = self._page_pks()
        tbody = page.content.decode().split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        cells = re.findall(r"<td>(.*?)</td>", tbody, flags=re.S)
        self.assertEqual(len(cells), 5, cells)
        self.assertIn("ColumnObject", cells[3])
        self.assertIn("detail-marker", cells[4])
        self.assertNotIn("detail-marker", cells[3])

    def test_detail_key_named_items_renders(self):
        # PR177-delta1: a detail key "items" must not shadow dict.items();
        # the formatter hides the internal "items" key and humanizes the rest.
        self.client.raise_request_exception = False
        AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=self.admin_user,
            detail={"items": "x", "other": 1, "object_repr": "Items Rose"},
        )
        page = self.client.get("/admin/audit-log/")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "items: x")
        self.assertContains(page, "Other: 1")
