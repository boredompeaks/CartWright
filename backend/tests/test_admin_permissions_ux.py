"""UX tests for the staff-role picker and advanced permissions section.

Base-fail/pass-on-head: the role-description module and the role-card widget,
advanced fieldset and account summary do not exist on base, so every rendered
markup assertion below fails there (and the module import fails at collection);
all of it passes once the presentation layer lands. Authorization semantics
are untouched: these tests pin the existing guards through the real admin view.
"""

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase

from backoffice.role_descriptions import (
    ROLE_DESCRIPTIONS,
    role_info,
)
from common.admin import CONFIRM_FIELD, CONFIRMATION_YES
from common.roles import (
    CAPABILITY_ROLES,
    ROLE_ADMIN,
    ROLE_MARKETING,
    ROLE_SUPERADMIN,
    ROLE_SUPPORT,
    STAFF_ROLES,
)
from common.testing import ApiTestCase

from .test_staff_roles_admin import user_change_post

TEST_PASSWORD = "S3cure-Passphrase!"
PRIVILEGE_FLAGS = ("is_staff", "is_superuser", "user_permissions")


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


class RoleDescriptionsTests(TestCase):
    def test_every_staff_role_has_a_plain_english_description(self):
        self.assertEqual(set(ROLE_DESCRIPTIONS), set(STAFF_ROLES))
        for role in STAFF_ROLES:
            with self.subTest(role=role):
                self.assertTrue(ROLE_DESCRIPTIONS[role].strip())

    def test_described_capabilities_stay_consistent_with_the_capability_map(self):
        for role in STAFF_ROLES:
            with self.subTest(role=role):
                expected = sorted(
                    capability
                    for capability, roles in CAPABILITY_ROLES.items()
                    if role in roles
                )
                info = role_info(role)
                self.assertEqual(
                    [capability["name"] for capability in info["capabilities"]],
                    expected,
                )
                self.assertEqual(info["description"], ROLE_DESCRIPTIONS[role])
                self.assertTrue(info["label"])

    def test_a_role_derives_the_surfaces_its_capabilities_unlock(self):
        support = role_info(ROLE_SUPPORT)
        urls = {surface["url"] for surface in support["surfaces"]}
        self.assertIn("/admin/orders/order/", urls)

        superadmin = role_info(ROLE_SUPERADMIN)
        self.assertIn(
            "platform.configure",
            [capability["name"] for capability in superadmin["capabilities"]],
        )


class RolePickerChangeFormTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "ux-root", "ux-root@example.com", TEST_PASSWORD
        )
        self.target = User.objects.create_user(
            username="ux-target",
            email="ux-target@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.url = f"/admin/auth/user/{self.target.id}/change/"
        self.client.force_login(self.root)

    def test_the_change_form_renders_role_cards_descriptions_and_advanced(self):
        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "role-picker")
        self.assertContains(res, "role-card")
        self.assertContains(res, "role-description")
        for role in STAFF_ROLES:
            with self.subTest(role=role):
                self.assertContains(res, ROLE_DESCRIPTIONS[role])
        self.assertContains(res, "Advanced (Django permissions)")
        self.assertContains(res, "/admin/onboarding/")

        marketing_pk = Group.objects.get(name=ROLE_MARKETING).pk
        self.assertContains(
            res, f'name="staff_roles" value="{marketing_pk}"', html=False
        )

        advanced = next(
            options
            for name, options in res.context["adminform"].fieldsets
            if name == "Advanced (Django permissions)"
        )
        self.assertIn("collapse", advanced["classes"])
        self.assertEqual(
            tuple(advanced["fields"]),
            ("is_staff", "is_superuser", "user_permissions"),
        )
        self.assertContains(res, "What this account can do")

    def test_the_role_picker_is_collapsed_until_opened(self):
        self.target.groups.add(Group.objects.get(name=ROLE_SUPPORT))

        res = self.client.get(self.url)
        content = res.content.decode()

        self.assertIn('<details class="role-picker">', content)
        self.assertIn("<summary>Staff roles: Support</summary>", content)
        self.assertNotIn('<details class="role-picker" open', content)

    def test_a_role_change_still_confirms_and_then_toggles_group_membership(self):
        marketing_pk = str(Group.objects.get(name=ROLE_MARKETING).pk)
        payload = user_change_post(
            self.target,
            is_staff="on",
            staff_roles=[marketing_pk],
        )

        step = self.client.post(self.url, payload)
        self.assertEqual(step.status_code, 200)
        self.assertTemplateUsed(step, "admin/action_confirmation.html")
        self.target.refresh_from_db()
        self.assertFalse(self.target.groups.filter(name=ROLE_MARKETING).exists())

        committed = self.client.post(
            self.url, {**payload, CONFIRM_FIELD: CONFIRMATION_YES}
        )
        self.assertEqual(committed.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.groups.filter(name=ROLE_MARKETING).exists())

    def test_the_summary_distinguishes_a_superuser_from_the_superadmin_role(self):
        target_root = User.objects.create_superuser(
            "ux-target-root", "ux-target-root@example.com", TEST_PASSWORD
        )
        res = self.client.get(f"/admin/auth/user/{target_root.id}/change/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Django superuser:")
        self.assertContains(res, "full access to the admin")
        self.assertNotContains(res, "superadmin role holder:")

        superadmin = make_role_user(ROLE_SUPERADMIN, "ux-superadmin")
        res = self.client.get(f"/admin/auth/user/{superadmin.id}/change/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "superadmin role holder:")
        self.assertContains(res, "management tier only")
        self.assertContains(res, "not a Django superuser")
        self.assertNotContains(res, "Django superuser:")


class StaffManageChangeFormGuardTests(ApiTestCase):
    def setUp(self):
        self.admin = make_role_user(ROLE_ADMIN, "ux-chief")
        self.target = User.objects.create_user(
            username="ux-staff",
            email="ux-staff@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.target.groups.add(Group.objects.get(name=ROLE_SUPPORT))
        self.url = f"/admin/auth/user/{self.target.id}/change/"
        self.client.force_login(self.admin)

    def test_privilege_flags_stay_readonly_for_a_staff_manage_holder(self):
        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 200)
        fields = res.context["adminform"].form.fields
        for flag in PRIVILEGE_FLAGS:
            with self.subTest(flag=flag):
                self.assertNotIn(flag, fields)

        delete_user = Permission.objects.get(
            content_type__app_label="auth", codename="delete_user"
        )
        posted = self.client.post(
            self.url,
            user_change_post(
                self.target,
                is_staff="on",
                is_superuser="on",
                user_permissions=[str(delete_user.pk)],
                staff_roles=[str(Group.objects.get(name=ROLE_SUPPORT).pk)],
            ),
        )
        self.assertEqual(posted.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_staff)
        self.assertFalse(self.target.is_superuser)
        self.assertEqual(self.target.user_permissions.count(), 0)

    def test_superadmin_is_not_offered_nor_grantable_without_platform_configure(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        offered = set(
            res.context["adminform"]
            .form.fields["staff_roles"]
            .queryset.values_list("name", flat=True)
        )
        self.assertNotIn(ROLE_SUPERADMIN, offered)
        self.assertEqual(offered, set(STAFF_ROLES) - {ROLE_SUPERADMIN})

        posted = self.client.post(
            self.url,
            user_change_post(
                self.target,
                is_staff="on",
                staff_roles=[str(Group.objects.get(name=ROLE_SUPERADMIN).pk)],
            ),
        )
        self.assertEqual(posted.status_code, 403)
        self.target.refresh_from_db()
        self.assertFalse(self.target.groups.filter(name=ROLE_SUPERADMIN).exists())
