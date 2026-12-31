"""RBAC guards on the user admin: self-edit, capability ceiling, view mapping
and the collapsed role picker.

Base-fail/pass-on-head: on base the self-edit form still offers ``staff_roles``
and the privilege flags, the role picker is an always-open ``div``, the
capability ceiling does not exist (so the superadmin tier may assign every
role), and ``staff.manage`` does not count as a read of the user rows (so the
superadmin role gets no view permission and no module entry). Those assertions
fail on base and pass once the guards and the presentation land; the tests
that re-pin behaviour which only had to survive untouched (readers, roles with
no capability, the POST field names) pass on both sides.
"""

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser, Group, Permission, User
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory

from common.admin import CONFIRM_FIELD, CONFIRMATION_YES
from common.permissions import user_has_capability, user_may_assign_role
from common.roles import (
    ROLE_ADMIN,
    ROLE_CATALOGUE,
    ROLE_FINANCE,
    ROLE_INVENTORY,
    ROLE_MARKETING,
    ROLE_SUPERADMIN,
    ROLE_SUPPORT,
    STAFF_ROLES,
)
from common.testing import ApiTestCase

from .test_staff_roles_admin import make_role_user, user_change_post

TEST_PASSWORD = "S3cure-Passphrase!"
SELF_NOTE_FRAGMENT = "change your own roles or permissions. Ask another admin."
USER_LIST = "/admin/auth/user/"


def request_for(user, method="get"):
    request = getattr(RequestFactory(), method)("/admin/")
    request.user = user
    return request


def role_pk(role):
    return str(Group.objects.get(name=role).pk)


def user_admin():
    return admin.site._registry[User]


def rendered_fields(res):
    return [
        field
        for _name, options in res.context["adminform"].fieldsets
        for field in options.get("fields", ())
    ]


def offered_roles(res):
    return set(
        res.context["adminform"]
        .form.fields["staff_roles"]
        .queryset.values_list("name", flat=True)
    )


class SelfEditGuardTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "guard-root", "guard-root@example.com", TEST_PASSWORD
        )
        self.chief = make_role_user(ROLE_ADMIN, "guard-chief")
        self.target = User.objects.create_user(
            username="guard-target",
            email="guard-target@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.target.groups.add(Group.objects.get(name=ROLE_SUPPORT))
        self.delete_user = Permission.objects.get(
            content_type__app_label="auth", codename="delete_user"
        )

    def self_url(self, user):
        return f"/admin/auth/user/{user.pk}/change/"

    def test_a_superuser_editing_self_sees_own_roles_and_flags_readonly(self):
        self.client.force_login(self.root)

        res = self.client.get(self.self_url(self.root))

        self.assertEqual(res.status_code, 200)
        self.assertNotIn("staff_roles", rendered_fields(res))
        fields = res.context["adminform"].form.fields
        for withheld in ("staff_roles", "is_staff", "is_superuser", "user_permissions"):
            with self.subTest(field=withheld):
                self.assertNotIn(withheld, fields)
        self.assertContains(res, SELF_NOTE_FRAGMENT)
        self.assertNotContains(res, 'name="staff_roles"')
        self.assertNotContains(res, 'name="is_superuser"')
        self.assertNotContains(res, "staff.manage")
        self.assertNotContains(res, "platform.configure")
        self.assertContains(res, "What this account can do")

    def test_a_superuser_cannot_post_a_role_change_on_self(self):
        self.client.force_login(self.root)

        res = self.client.post(
            self.self_url(self.root),
            user_change_post(self.root, staff_roles=[role_pk(ROLE_ADMIN)]),
        )

        self.assertEqual(res.status_code, 403)
        self.root.refresh_from_db()
        self.assertFalse(self.root.groups.exists())

    def test_a_superuser_cannot_post_a_flag_change_on_self(self):
        self.client.force_login(self.root)

        granted = self.client.post(
            self.self_url(self.root),
            user_change_post(self.root, user_permissions=[str(self.delete_user.pk)]),
        )
        self.assertEqual(granted.status_code, 403)
        stripped = self.client.post(
            self.self_url(self.root), user_change_post(self.root, is_staff="")
        )
        self.assertEqual(stripped.status_code, 403)

        self.root.refresh_from_db()
        self.assertTrue(self.root.is_staff)
        self.assertTrue(self.root.is_superuser)
        self.assertEqual(self.root.user_permissions.count(), 0)

    def test_a_superuser_can_still_edit_own_profile_fields(self):
        self.client.force_login(self.root)

        res = self.client.post(
            self.self_url(self.root),
            user_change_post(self.root, email="guard-root-new@example.com"),
        )

        self.assertEqual(res.status_code, 302)
        self.root.refresh_from_db()
        self.assertEqual(self.root.email, "guard-root-new@example.com")

    def test_an_admin_editing_self_sees_own_roles_hidden_and_cannot_post_them(self):
        self.client.force_login(self.chief)

        page = self.client.get(self.self_url(self.chief))
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("staff_roles", rendered_fields(page))
        self.assertNotIn("staff_roles", page.context["adminform"].form.fields)
        self.assertContains(page, SELF_NOTE_FRAGMENT)
        self.assertNotContains(page, 'name="staff_roles"')

        posted = self.client.post(
            self.self_url(self.chief),
            user_change_post(self.chief, staff_roles=[role_pk(ROLE_MARKETING)]),
        )
        self.assertEqual(posted.status_code, 403)
        self.chief.refresh_from_db()
        self.assertEqual(
            set(self.chief.groups.values_list("name", flat=True)), {ROLE_ADMIN}
        )

        flagged = self.client.post(
            self.self_url(self.chief), user_change_post(self.chief, is_superuser="on")
        )
        self.assertEqual(flagged.status_code, 403)
        self.chief.refresh_from_db()
        self.assertFalse(self.chief.is_superuser)

        renamed = self.client.post(
            self.self_url(self.chief),
            user_change_post(self.chief, email="guard-chief-new@example.com"),
        )
        self.assertEqual(renamed.status_code, 302)
        self.chief.refresh_from_db()
        self.assertEqual(self.chief.email, "guard-chief-new@example.com")

    def test_editing_another_user_still_confirms_and_then_toggles_the_role(self):
        self.client.force_login(self.chief)
        url = f"/admin/auth/user/{self.target.pk}/change/"
        payload = user_change_post(
            self.target, is_staff="on", staff_roles=[role_pk(ROLE_MARKETING)]
        )

        step = self.client.post(url, payload)
        self.assertEqual(step.status_code, 200)
        self.assertTemplateUsed(step, "admin/action_confirmation.html")
        self.target.refresh_from_db()
        self.assertFalse(self.target.groups.filter(name=ROLE_MARKETING).exists())

        committed = self.client.post(url, {**payload, CONFIRM_FIELD: CONFIRMATION_YES})
        self.assertEqual(committed.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.groups.filter(name=ROLE_MARKETING).exists())

    def test_a_reader_role_editing_self_sees_the_note_and_no_role_editor(self):
        reader = make_role_user(ROLE_SUPPORT, "guard-reader")
        self.client.force_login(reader)

        res = self.client.get(self.self_url(reader))

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, SELF_NOTE_FRAGMENT)
        self.assertNotContains(res, 'name="staff_roles"')
        self.assertNotIn("staff_roles", rendered_fields(res))

    def test_a_self_row_cannot_be_deleted_through_the_admin(self):
        model_admin = user_admin()
        self.assertFalse(
            model_admin.has_delete_permission(request_for(self.root), self.root)
        )
        self.assertTrue(
            model_admin.has_delete_permission(request_for(self.root), self.target)
        )

    def test_a_direct_role_sync_on_self_is_refused(self):
        form = type(
            "FakeForm",
            (),
            {"cleaned_data": {"staff_roles": [Group.objects.get(name=ROLE_SUPPORT)]}},
        )()
        with self.assertRaises(PermissionDenied):
            user_admin()._apply_staff_roles(request_for(self.root), self.root, form)
        self.assertFalse(self.root.groups.exists())


class CapabilityCeilingTests(ApiTestCase):
    def setUp(self):
        self.target = User.objects.create_user(
            username="ceiling-target",
            email="ceiling-target@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.url = f"/admin/auth/user/{self.target.pk}/change/"

    def post_roles(self, actor, roles, confirm=False, **extra):
        self.client.force_login(actor)
        payload = user_change_post(
            self.target,
            staff_roles=[role_pk(role) for role in roles],
            **extra,
        )
        if confirm:
            payload[CONFIRM_FIELD] = CONFIRMATION_YES
        return self.client.post(self.url, payload)

    def test_the_guard_matrix_reads_from_the_capability_map(self):
        assignments = {
            ROLE_SUPPORT: {ROLE_SUPPORT},
            ROLE_CATALOGUE: {ROLE_CATALOGUE},
            ROLE_INVENTORY: {ROLE_INVENTORY},
            ROLE_MARKETING: {ROLE_MARKETING},
            ROLE_FINANCE: {ROLE_FINANCE},
            ROLE_ADMIN: {
                ROLE_SUPPORT,
                ROLE_CATALOGUE,
                ROLE_INVENTORY,
                ROLE_MARKETING,
                ROLE_FINANCE,
                ROLE_ADMIN,
            },
            ROLE_SUPERADMIN: {ROLE_SUPERADMIN},
        }
        self.assertEqual(set(assignments), set(STAFF_ROLES))
        for actor_role, allowed in assignments.items():
            actor = make_role_user(actor_role, f"assign-matrix-{actor_role}")
            for role in STAFF_ROLES:
                with self.subTest(actor=actor_role, role=role):
                    self.assertIs(user_may_assign_role(actor, role), role in allowed)

    def test_the_superadmin_tier_cannot_assign_or_remove_an_operational_role(self):
        self.target.groups.add(Group.objects.get(name=ROLE_SUPPORT))
        actor = make_role_user(ROLE_SUPERADMIN, "ceiling-tier")
        self.client.force_login(actor)

        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(offered_roles(page), {ROLE_SUPERADMIN})

        posted = self.client.post(
            self.url, user_change_post(self.target, staff_roles=[role_pk(ROLE_ADMIN)])
        )
        self.assertEqual(posted.status_code, 403)
        self.target.refresh_from_db()
        self.assertEqual(
            set(self.target.groups.values_list("name", flat=True)), {ROLE_SUPPORT}
        )

    def test_the_superadmin_tier_can_still_assign_its_own_role(self):
        actor = make_role_user(ROLE_SUPERADMIN, "ceiling-tier-grant")
        self.client.force_login(actor)

        step = self.post_roles(actor, [ROLE_SUPERADMIN])
        self.assertEqual(step.status_code, 200)
        committed = self.post_roles(actor, [ROLE_SUPERADMIN], confirm=True)
        self.assertEqual(committed.status_code, 302)
        self.target.refresh_from_db()
        self.assertTrue(self.target.groups.filter(name=ROLE_SUPERADMIN).exists())

    def test_an_admin_is_offered_and_may_assign_every_operational_role(self):
        chief = make_role_user(ROLE_ADMIN, "ceiling-chief")
        self.client.force_login(chief)

        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(offered_roles(page), set(STAFF_ROLES) - {ROLE_SUPERADMIN})

        step = self.post_roles(chief, [ROLE_ADMIN, ROLE_FINANCE])
        self.assertEqual(step.status_code, 200)
        committed = self.post_roles(chief, [ROLE_ADMIN, ROLE_FINANCE], confirm=True)
        self.assertEqual(committed.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(
            set(self.target.groups.values_list("name", flat=True)),
            {ROLE_ADMIN, ROLE_FINANCE},
        )

    def test_an_admin_cannot_assign_the_top_tier(self):
        chief = make_role_user(ROLE_ADMIN, "ceiling-chief-top")

        res = self.post_roles(chief, [ROLE_SUPERADMIN])

        self.assertEqual(res.status_code, 403)
        self.target.refresh_from_db()
        self.assertFalse(self.target.groups.exists())

    def test_reader_roles_without_staff_manage_cannot_change_or_assign(self):
        for role in (ROLE_SUPPORT, ROLE_FINANCE):
            with self.subTest(role=role):
                actor = make_role_user(role, f"ceiling-reader-{role}")
                res = self.post_roles(actor, [ROLE_MARKETING])
                self.assertEqual(res.status_code, 403)
                self.target.refresh_from_db()
                self.assertFalse(self.target.groups.exists())

    def test_the_django_superuser_may_assign_every_role(self):
        root = User.objects.create_superuser(
            "ceiling-root", "ceiling-root@example.com", TEST_PASSWORD
        )
        self.client.force_login(root)

        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(offered_roles(page), set(STAFF_ROLES))

        flags = {"is_staff": "on"}
        step = self.post_roles(
            root, [ROLE_SUPERADMIN, ROLE_ADMIN], confirm=False, **flags
        )
        self.assertEqual(step.status_code, 200)
        committed = self.post_roles(
            root, [ROLE_SUPERADMIN, ROLE_ADMIN], confirm=True, **flags
        )
        self.assertEqual(committed.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(
            set(self.target.groups.values_list("name", flat=True)),
            {ROLE_SUPERADMIN, ROLE_ADMIN},
        )

    def test_no_unauthenticated_caller_is_granted_a_role(self):
        self.assertFalse(user_may_assign_role(None, ROLE_SUPPORT))
        self.assertFalse(user_may_assign_role(AnonymousUser(), ROLE_SUPPORT))


class UserSurfaceViewMappingTests(ApiTestCase):
    VIEW_ROLES = {ROLE_SUPPORT, ROLE_FINANCE, ROLE_ADMIN, ROLE_SUPERADMIN}
    CHANGE_ROLES = {ROLE_ADMIN, ROLE_SUPERADMIN}

    def setUp(self):
        self.target = User.objects.create_user(
            username="view-target",
            email="view-target@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.change_url = f"/admin/auth/user/{self.target.pk}/change/"

    def test_the_role_to_view_mapping(self):
        model_admin = user_admin()
        for role in STAFF_ROLES:
            user = make_role_user(role, f"view-matrix-{role}")
            request = request_for(user)
            with self.subTest(role=role):
                self.assertIs(
                    model_admin.has_view_permission(request), role in self.VIEW_ROLES
                )
                self.assertIs(
                    model_admin.has_module_permission(request),
                    role in self.VIEW_ROLES,
                )
                self.assertIs(
                    model_admin.has_change_permission(request),
                    role in self.CHANGE_ROLES,
                )

    def test_the_superadmin_tier_reaches_the_list_and_the_change_form(self):
        tier = make_role_user(ROLE_SUPERADMIN, "view-tier")
        model_admin = user_admin()
        self.assertTrue(model_admin.has_view_permission(request_for(tier)))
        self.assertTrue(model_admin.has_module_permission(request_for(tier)))

        self.client.force_login(tier)
        index = self.client.get("/admin/")
        self.assertEqual(index.status_code, 200)
        self.assertContains(index, USER_LIST)
        self.assertEqual(self.client.get(USER_LIST).status_code, 200)
        res = self.client.get(self.change_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, self.target.username)

    def test_a_reader_role_lists_users_but_gets_no_role_or_flag_editor(self):
        self.client.force_login(make_role_user(ROLE_SUPPORT, "view-support"))

        self.assertEqual(self.client.get(USER_LIST).status_code, 200)
        res = self.client.get(self.change_url)
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'name="staff_roles"')
        self.assertNotContains(res, 'name="is_staff"')
        self.assertNotContains(res, 'name="is_superuser"')
        self.assertNotIn("staff_roles", rendered_fields(res))

        refused = self.client.post(
            self.change_url,
            user_change_post(
                self.target, is_staff="on", staff_roles=[role_pk(ROLE_MARKETING)]
            ),
        )
        self.assertEqual(refused.status_code, 403)
        self.target.refresh_from_db()
        self.assertFalse(self.target.groups.exists())

    def test_a_role_with_neither_capability_is_denied_and_hidden(self):
        for role in (ROLE_CATALOGUE, ROLE_INVENTORY, ROLE_MARKETING):
            with self.subTest(role=role):
                self.client.force_login(make_role_user(role, f"view-none-{role}"))
                self.assertEqual(self.client.get(USER_LIST).status_code, 403)
                index = self.client.get("/admin/")
                self.assertEqual(index.status_code, 200)
                self.assertNotContains(index, USER_LIST)

    def test_an_ordinary_staff_account_without_a_role_sees_nothing(self):
        plain = User.objects.create_user(
            username="view-plain",
            email="view-plain@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        model_admin = user_admin()
        self.assertFalse(model_admin.has_view_permission(request_for(plain)))
        self.assertFalse(model_admin.has_module_permission(request_for(plain)))
        self.assertFalse(user_has_capability(plain, "staff.manage"))


class CollapsedRolePickerTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "picker-root", "picker-root@example.com", TEST_PASSWORD
        )
        self.target = User.objects.create_user(
            username="picker-target",
            email="picker-target@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.url = f"/admin/auth/user/{self.target.pk}/change/"
        self.client.force_login(self.root)

    def test_the_picker_is_a_collapsed_details_element_with_a_role_summary(self):
        self.target.groups.add(
            Group.objects.get(name=ROLE_SUPPORT),
            Group.objects.get(name=ROLE_MARKETING),
        )

        res = self.client.get(self.url)
        content = res.content.decode()

        self.assertEqual(res.status_code, 200)
        self.assertIn('<details class="role-picker">', content)
        self.assertNotIn('<details class="role-picker" open', content)
        self.assertIn("<summary>Staff roles: Marketing, Support</summary>", content)
        self.assertContains(res, "role-card")
        self.assertContains(res, "role-description")

    def test_the_summary_says_none_selected_when_no_role_is_held(self):
        res = self.client.get(self.url)

        self.assertContains(res, "<summary>Staff roles: None selected</summary>")

    def test_the_checkboxes_keep_their_post_names_values_and_checked_state(self):
        self.target.groups.add(Group.objects.get(name=ROLE_SUPPORT))

        res = self.client.get(self.url)
        content = res.content.decode()

        for role in STAFF_ROLES:
            with self.subTest(role=role):
                pk = role_pk(role)
                self.assertIn(f'name="staff_roles" value="{pk}"', content)
                self.assertIn(f'id="id_staff_roles_{pk}"', content)
        support_pk = role_pk(ROLE_SUPPORT)
        self.assertIn(f'id="id_staff_roles_{support_pk}" checked>', content)
        marketing_pk = role_pk(ROLE_MARKETING)
        self.assertNotIn(f'id="id_staff_roles_{marketing_pk}" checked>', content)

    def test_the_technical_help_text_is_gone(self):
        res = self.client.get(self.url)

        self.assertContains(res, "Pick what this person can do.")
        self.assertNotContains(res, "RBAC map (spec 1.1)")
        self.assertNotContains(res, "staff.manage")
        self.assertNotContains(res, "platform.configure")
        self.assertNotContains(res, "change your own roles")
