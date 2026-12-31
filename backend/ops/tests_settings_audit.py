import base64

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group, User
from django.test import TestCase, tag
from django.test.client import RequestFactory

from common.audit import is_excluded_field
from common.models import AuditEvent
from common.roles import ROLE_SUPPORT
from ops.admin import SiteSettingsAdmin
from ops.models import SiteSettings

TEST_PASSWORD = "S3cure-Passphrase!"
CHANGE_URL = "/admin/ops/sitesettings/1/change/"
ACTION = "site_settings_updated"


def _payload(row, **overrides):
    data = {
        "name": row.name,
        "locale": row.locale,
        "support_email": row.support_email,
        "support_phone": row.support_phone,
        "whatsapp_number": row.whatsapp_number,
        "whatsapp_message": row.whatsapp_message,
        "instagram_url": row.instagram_url,
        "return_window_days": ""
        if row.return_window_days is None
        else str(row.return_window_days),
        "_save": "Save",
    }
    if row.maintenance_mode:
        data["maintenance_mode"] = "on"
    data.update(overrides)
    return data


@tag("ops")
class SiteSettingsAuditTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser(
            "boss", "boss@example.com", TEST_PASSWORD
        )
        self.assertTrue(self.client.login(username="boss", password=TEST_PASSWORD))
        self.row = SiteSettings.load()
        self.row.support_email = "care@maison.example"
        self.row.name = "Maison Test"
        self.row.save()

    def _events(self):
        return [
            event
            for event in AuditEvent.objects.all()
            if event.detail.get("action") == ACTION
        ]

    def test_admin_fieldset_help_is_merchant_facing(self):
        admin = SiteSettingsAdmin(SiteSettings, AdminSite())
        descriptions = " ".join(
            str(fieldset[1].get("description", "")) for fieldset in admin.fieldsets
        )
        self.assertIn("Return window", descriptions)
        for leak in (
            "/api/v1/store/config/",
            "/api/settings/",
            "SPEC-3-06",
            "returns gate",
            "BCP 47",
            "maintenance_mode",
            "publish",
        ):
            self.assertNotIn(leak, descriptions)

    def test_change_writes_actor_and_only_changed_fields_diff(self):
        res = self.client.post(
            CHANGE_URL,
            _payload(
                self.row,
                support_email="ops@maison.example",
                maintenance_mode="on",
            ),
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        events = self._events()
        self.assertEqual(len(events), 1, events)
        event = events[0]
        self.assertEqual(event.event_type, AuditEvent.EventType.CATALOGUE_UPDATED)
        self.assertEqual(event.source, AuditEvent.Source.ADMIN)
        self.assertEqual(event.actor, self.boss)
        self.assertEqual(event.detail["model"], "ops.sitesettings")
        self.assertEqual(event.detail["object_id"], "1")
        changes = {c["field"]: c for c in event.detail["changes"]}
        self.assertEqual(
            changes,
            {
                "maintenance_mode": {
                    "field": "maintenance_mode",
                    "before": False,
                    "after": True,
                },
                "support_email": {
                    "field": "support_email",
                    "before": "<redacted>",
                    "after": "<redacted>",
                },
            },
        )

    def test_no_change_save_writes_no_audit_event(self):
        """Decision: a save that moves no field is not a change, so it must
        not spam the trail (``updated_at`` alone never counts)."""
        res = self.client.post(CHANGE_URL, _payload(self.row), follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._events(), [])

    def test_first_create_via_save_model_records_before_none(self):
        """Probe: admin add is permission-blocked, but a direct save_model
        create (no stored row) still audits with before=None per field."""
        SiteSettings.objects.all().delete()
        obj = SiteSettings(name="Brand New", support_email="new@maison.example")
        request = RequestFactory().post(CHANGE_URL)
        request.user = self.boss
        from django.contrib import admin as django_admin

        SiteSettingsAdmin(SiteSettings, django_admin.site).save_model(
            request, obj, form=None, change=False
        )
        events = self._events()
        self.assertEqual(len(events), 1, events)
        changes = {c["field"]: c for c in events[0].detail["changes"]}
        self.assertEqual(changes["name"]["before"], None)
        self.assertEqual(changes["name"]["after"], "Brand New")
        self.assertEqual(changes["support_email"]["after"], "<redacted>")
        self.assertEqual(events[0].actor, self.boss)

    # Same 1x1 transparent PNG ops/tests.py uses for the logo field.
    _PNG = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
        "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
    )

    def _set_logo(self, tmp, name="mark.png"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        with self.settings(MEDIA_ROOT=tmp):
            self.row.logo.save(
                name,
                SimpleUploadedFile(name, self._PNG, content_type="image/png"),
                save=True,
            )
        self.row.refresh_from_db()

    def test_no_change_save_with_logo_set_writes_no_event(self):
        """Blind probe: an unchanged logo (FieldFile vs stored path) must
        not manufacture a spurious diff."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._set_logo(tmp)
            with self.settings(MEDIA_ROOT=tmp):
                res = self.client.post(CHANGE_URL, _payload(self.row), follow=True)
            self.assertEqual(res.status_code, 200, res.content[:500])
            self.assertEqual(self._events(), [])

    def test_logo_only_change_records_stored_paths(self):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile

        with tempfile.TemporaryDirectory() as tmp:
            self._set_logo(tmp)
            with self.settings(MEDIA_ROOT=tmp):
                res = self.client.post(
                    CHANGE_URL,
                    _payload(
                        self.row,
                        logo=SimpleUploadedFile(
                            "mark2.png", self._PNG, content_type="image/png"
                        ),
                    ),
                    follow=True,
                )
            self.assertEqual(res.status_code, 200, res.content[:500])
            events = self._events()
            self.assertEqual(len(events), 1, events)
            self.assertEqual(
                events[0].detail["changes"],
                [
                    {
                        "field": "logo",
                        "before": "branding/mark.png",
                        "after": "branding/mark2.png",
                    }
                ],
            )

    def test_non_settings_capable_user_blocked_and_writes_nothing(self):
        support = User.objects.create_user(
            username="supporter",
            email="supporter@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        support.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        self.client.force_login(support)
        self.assertEqual(self.client.get(CHANGE_URL).status_code, 403)
        res = self.client.post(
            CHANGE_URL,
            _payload(self.row, support_email="hijack@maison.example"),
        )
        self.assertEqual(res.status_code, 403)
        self.row.refresh_from_db()
        self.assertEqual(self.row.support_email, "care@maison.example")
        self.assertEqual(self._events(), [])

    def test_add_and_delete_stay_permission_blocked(self):
        """Deletion decision: the admin allows no delete (and no add), so
        there is no delete path to audit; the singleton is edit-only."""
        from django.contrib import admin as django_admin

        model_admin = django_admin.site._registry[SiteSettings]
        request = RequestFactory().get(CHANGE_URL)
        request.user = self.boss
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request, self.row))
        res = self.client.post("/admin/ops/sitesettings/1/delete/", {"post": "yes"})
        self.assertEqual(res.status_code, 403)
        self.assertTrue(SiteSettings.objects.filter(pk=1).exists())
        self.assertEqual(self._events(), [])

    def test_contact_values_never_reach_detail_or_log(self):
        """Retention forbids email/phone in log output (docs/retention.md),
        and AuditEvent.record mirrors detail to the common.audit log, so
        contact fields must audit redacted, not verbatim."""
        with self.assertLogs("common.audit", level="INFO") as logs:
            res = self.client.post(
                CHANGE_URL,
                _payload(
                    self.row,
                    support_email="ops@maison.example",
                    support_phone="+91 11111 22222",
                    whatsapp_number="919999999999",
                ),
                follow=True,
            )
        self.assertEqual(res.status_code, 200)
        events = self._events()
        self.assertEqual(len(events), 1, events)
        detail = str(events[0].detail)
        logged = "\n".join(logs.output)
        for raw in (
            "care@maison.example",
            "ops@maison.example",
            "+91 11111 22222",
            "919999999999",
        ):
            with self.subTest(raw=raw):
                self.assertNotIn(raw, detail)
                self.assertNotIn(raw, logged)
        changes = {c["field"]: c for c in events[0].detail["changes"]}
        self.assertEqual(
            set(changes), {"support_email", "support_phone", "whatsapp_number"}
        )
        for change in changes.values():
            self.assertEqual(change["before"], "<redacted>")
            self.assertEqual(change["after"], "<redacted>")

    def test_no_settings_field_is_credential_bearing(self):
        """Sensitive-field probe: no SiteSettings field matches the audit
        denylist, and record()'s sanitizer remains the backstop (contact
        redaction above covers the retention-forbidden values)."""
        excluded = [
            f.name
            for f in SiteSettings._meta.concrete_fields
            if is_excluded_field(f.name)
        ]
        self.assertEqual(excluded, [])
