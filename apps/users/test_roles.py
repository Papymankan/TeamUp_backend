from django.core.exceptions import ValidationError
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIRequestFactory

from apps.users.models import Organization, User
from apps.users.permissions import (
    IsAuthenticatedMember,
    IsGlobalAdmin,
    IsGlobalAdminOrOrganizationSupport,
    IsMember,
    IsOrganizationSupport,
)


class RoleModelTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.get(slug="organization-1")

    def test_normal_user_creation_defaults_to_member(self):
        user = User.objects.create_user(
            email="normal-role@example.com",
            password="secure-test-password",
        )
        self.assertEqual(user.role, User.Role.MEMBER)
        self.assertEqual(user.organization, self.organization)

    def test_global_admin_may_have_no_organization(self):
        user = User.objects.create_user(
            email="global-role@example.com",
            password="secure-test-password",
            role=User.Role.GLOBAL_ADMIN,
        )
        self.assertEqual(user.role, User.Role.GLOBAL_ADMIN)
        self.assertIsNone(user.organization)

    def test_support_must_have_an_organization(self):
        user = User.objects.create_user(
            email="support-role@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization,
        )
        self.assertEqual(user.role, User.Role.ORGANIZATION_SUPPORT)
        self.assertEqual(user.organization, self.organization)

        with self.assertRaises(ValueError):
            User.objects.create_user(
                email="invalid-support@example.com",
                password="secure-test-password",
                role=User.Role.ORGANIZATION_SUPPORT,
                organization=None,
            )

    def test_member_must_have_an_organization(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(
                email="invalid-member@example.com",
                password="secure-test-password",
                organization=None,
                role=User.Role.MEMBER,
            )

    def test_create_superuser_is_valid_global_admin(self):
        user = User.objects.create_superuser(
            email="superuser-role@example.com",
            password="secure-test-password",
        )
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)
        self.assertEqual(user.role, User.Role.GLOBAL_ADMIN)
        self.assertIsNone(user.organization)

    def test_role_and_organization_invariants_are_enforced_by_clean(self):
        global_admin = User(
            email="invalid-global@example.com",
            role=User.Role.GLOBAL_ADMIN,
            organization=self.organization,
        )
        with self.assertRaises(ValidationError):
            global_admin.clean()

        member = User(
            email="invalid-clean-member@example.com",
            role=User.Role.MEMBER,
            organization=None,
        )
        with self.assertRaises(ValidationError):
            member.clean()


class RolePermissionTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.get(slug="organization-1")
        self.factory = APIRequestFactory()
        self.member = User.objects.create_user(
            email="member-permission@example.com",
            password="secure-test-password",
        )
        self.support = User.objects.create_user(
            email="support-permission@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization,
        )
        self.global_admin = User.objects.create_user(
            email="global-permission@example.com",
            password="secure-test-password",
            role=User.Role.GLOBAL_ADMIN,
        )

    def check_permission(self, permission, user):
        request = self.factory.get("/")
        request.user = user
        return permission().has_permission(request, None)

    def test_each_role_passes_its_corresponding_permission(self):
        self.assertTrue(self.check_permission(IsMember, self.member))
        self.assertTrue(
            self.check_permission(IsAuthenticatedMember, self.member)
        )
        self.assertTrue(
            self.check_permission(IsOrganizationSupport, self.support)
        )
        self.assertTrue(self.check_permission(IsGlobalAdmin, self.global_admin))

    def test_roles_are_denied_other_role_permissions(self):
        self.assertFalse(self.check_permission(IsGlobalAdmin, self.member))
        self.assertFalse(
            self.check_permission(IsOrganizationSupport, self.member)
        )
        self.assertFalse(self.check_permission(IsMember, self.support))
        self.assertFalse(self.check_permission(IsMember, self.global_admin))
        self.assertFalse(
            self.check_permission(IsOrganizationSupport, self.global_admin)
        )

    def test_combined_support_permission_distinguishes_roles(self):
        permission = IsGlobalAdminOrOrganizationSupport
        self.assertTrue(
            self.check_permission(permission, self.global_admin)
        )
        self.assertTrue(self.check_permission(permission, self.support))
        self.assertFalse(self.check_permission(permission, self.member))

    def test_unauthenticated_user_is_denied_all_role_permissions(self):
        request = self.factory.get("/")
        request.user = AnonymousUser()
        for permission in (
            IsGlobalAdmin,
            IsOrganizationSupport,
            IsMember,
            IsAuthenticatedMember,
            IsGlobalAdminOrOrganizationSupport,
        ):
            self.assertFalse(permission().has_permission(request, None))


class RoleMigrationTests(TransactionTestCase):
    migrate_from = [("users", "0009_organization_and_user_relationship")]
    migrate_to = [("users", "0010_user_role")]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        HistoricalUser = old_apps.get_model("users", "User")
        HistoricalOrganization = old_apps.get_model("users", "Organization")
        organization, _ = HistoricalOrganization.objects.get_or_create(
            slug="organization-1",
            defaults={
                "name": "Organization 1",
                "is_active": True,
            },
        )
        self.user_id = HistoricalUser.objects.create(
            email="historical-member@example.com",
            password="!",
            is_active=True,
            is_staff=False,
            is_superuser=False,
            organization=organization,
        ).pk

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_historical_user_receives_member_role(self):
        apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_to
        ).apps
        User = apps.get_model("users", "User")
        user = User.objects.get(pk=self.user_id)
        self.assertEqual(user.role, "member")
