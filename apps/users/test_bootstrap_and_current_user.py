import importlib
import os
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.users.models import Organization


User = get_user_model()
VALID_PASSWORD = "Bootstrap-Password-93!"
BOOTSTRAP_MIGRATION = importlib.import_module(
    "apps.users.migrations.0015_bootstrap_global_admin"
)
BOOTSTRAP_MIGRATION_TARGET = ("users", "0015_bootstrap_global_admin")


class BootstrapGlobalAdminMigrationTests(TestCase):
    def run_bootstrap(self, variables):
        with patch.dict(os.environ, variables, clear=True):
            historical_apps = MigrationExecutor(
                connection
            ).loader.project_state([BOOTSTRAP_MIGRATION_TARGET]).apps
            HistoricalUser = historical_apps.get_model("users", "User")
            self.assertFalse(hasattr(HistoricalUser, "set_password"))
            schema_editor = SimpleNamespace(
                connection=SimpleNamespace(alias=connection.alias)
            )
            BOOTSTRAP_MIGRATION.bootstrap_initial_global_admin(
                historical_apps,
                schema_editor,
            )

    def test_disabled_bootstrap_does_not_create_an_account(self):
        organization_count = Organization.objects.count()

        self.run_bootstrap({"BOOTSTRAP_ADMIN_ENABLED": "false"})

        self.assertFalse(User.objects.filter(role=User.Role.GLOBAL_ADMIN).exists())
        self.assertEqual(Organization.objects.count(), organization_count)

    def test_enabled_bootstrap_creates_verified_hashed_global_admin(self):
        self.run_bootstrap(
            {
                "BOOTSTRAP_ADMIN_ENABLED": "true",
                "BOOTSTRAP_ADMIN_EMAIL": "  Initial.Admin@Example.com ",
                "BOOTSTRAP_ADMIN_PASSWORD": VALID_PASSWORD,
            }
        )

        admin = User.objects.get(email="initial.admin@example.com")
        self.assertEqual(admin.role, User.Role.GLOBAL_ADMIN)
        self.assertIsNone(admin.organization)
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.is_active)
        self.assertTrue(admin.email_verified)
        self.assertEqual(admin.approval_status, User.ApprovalStatus.APPROVED)
        self.assertEqual(admin.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertTrue(admin.check_password(VALID_PASSWORD))
        self.assertNotEqual(admin.password, VALID_PASSWORD)

    def test_repeated_bootstrap_does_not_duplicate_or_reset_admin(self):
        variables = {
            "BOOTSTRAP_ADMIN_ENABLED": "true",
            "BOOTSTRAP_ADMIN_EMAIL": "initial.admin@example.com",
            "BOOTSTRAP_ADMIN_PASSWORD": VALID_PASSWORD,
        }
        self.run_bootstrap(variables)
        admin = User.objects.get(email="initial.admin@example.com")
        admin.set_password("Existing-Password-82!")
        admin.save(update_fields=["password"])

        self.run_bootstrap(variables)

        self.assertEqual(
            User.objects.filter(role=User.Role.GLOBAL_ADMIN).count(),
            1,
        )
        admin.refresh_from_db()
        self.assertTrue(admin.check_password("Existing-Password-82!"))

    def test_bootstrap_refuses_to_change_an_existing_non_admin_account(self):
        existing = User.objects.create_user(
            email="initial.admin@example.com",
            password="Existing-Password-82!",
            first_name="Existing",
        )

        with self.assertRaisesRegex(RuntimeError, "non-admin account"):
            self.run_bootstrap(
                {
                    "BOOTSTRAP_ADMIN_ENABLED": "true",
                    "BOOTSTRAP_ADMIN_EMAIL": existing.email,
                    "BOOTSTRAP_ADMIN_PASSWORD": VALID_PASSWORD,
                }
            )

        existing.refresh_from_db()
        self.assertEqual(existing.first_name, "Existing")
        self.assertTrue(existing.check_password("Existing-Password-82!"))
        self.assertEqual(User.objects.count(), 1)

    def test_enabled_bootstrap_requires_valid_credentials(self):
        cases = (
            (
                {"BOOTSTRAP_ADMIN_ENABLED": "true"},
                "BOOTSTRAP_ADMIN_EMAIL is required",
            ),
            (
                {
                    "BOOTSTRAP_ADMIN_ENABLED": "true",
                    "BOOTSTRAP_ADMIN_EMAIL": "not-an-email",
                    "BOOTSTRAP_ADMIN_PASSWORD": VALID_PASSWORD,
                },
                "BOOTSTRAP_ADMIN_EMAIL must be a valid email",
            ),
            (
                {
                    "BOOTSTRAP_ADMIN_ENABLED": "true",
                    "BOOTSTRAP_ADMIN_EMAIL": "admin@example.com",
                },
                "BOOTSTRAP_ADMIN_PASSWORD is required",
            ),
            (
                {
                    "BOOTSTRAP_ADMIN_ENABLED": "true",
                    "BOOTSTRAP_ADMIN_EMAIL": "admin@example.com",
                    "BOOTSTRAP_ADMIN_PASSWORD": "short",
                },
                "password requirements",
            ),
        )

        for variables, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                with self.assertRaisesRegex(RuntimeError, expected_error):
                    self.run_bootstrap(variables)
        self.assertFalse(User.objects.exists())


class BootstrapGlobalAdminExecutorTests(TransactionTestCase):
    def test_migration_executor_creates_admin_from_historical_model(self):
        migration_from = ("users", "0014_organizationmanagementaction_and_more")
        executor = MigrationExecutor(connection)
        executor.migrate([migration_from])

        with patch.dict(
            os.environ,
            {
                "BOOTSTRAP_ADMIN_ENABLED": "true",
                "BOOTSTRAP_ADMIN_EMAIL": "executor.admin@example.com",
                "BOOTSTRAP_ADMIN_PASSWORD": VALID_PASSWORD,
            },
            clear=True,
        ):
            MigrationExecutor(connection).migrate([BOOTSTRAP_MIGRATION_TARGET])

        admin = User.objects.get(email="executor.admin@example.com")
        self.assertEqual(admin.role, User.Role.GLOBAL_ADMIN)
        self.assertIsNone(admin.organization)
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.is_active)
        self.assertTrue(admin.email_verified)
        self.assertEqual(admin.approval_status, User.ApprovalStatus.APPROVED)
        self.assertEqual(admin.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertTrue(admin.check_password(VALID_PASSWORD))
        self.assertNotEqual(admin.password, VALID_PASSWORD)

    def tearDown(self):
        with patch.dict(os.environ, {"BOOTSTRAP_ADMIN_ENABLED": "false"}):
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()


class CurrentUserEndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.organization = Organization.objects.get(slug="organization-1")

    def test_me_returns_safe_identity_for_each_role(self):
        users = (
            (
                User.objects.create_user(
                    email="me-member@example.com",
                    password=VALID_PASSWORD,
                    first_name="Ali",
                    last_name="Ahmadi",
                    organization=self.organization,
                    role=User.Role.MEMBER,
                ),
                {
                    "id": None,
                    "email": "me-member@example.com",
                    "first_name": "Ali",
                    "last_name": "Ahmadi",
                    "role": "member",
                    "organization": {
                        "id": self.organization.pk,
                        "name": self.organization.name,
                        "slug": self.organization.slug,
                    },
                },
            ),
            (
                User.objects.create_user(
                    email="me-support@example.com",
                    password=VALID_PASSWORD,
                    first_name="Support",
                    last_name="User",
                    organization=self.organization,
                    role=User.Role.ORGANIZATION_SUPPORT,
                ),
                {
                    "id": None,
                    "email": "me-support@example.com",
                    "first_name": "Support",
                    "last_name": "User",
                    "role": "organization_support",
                    "organization": {
                        "id": self.organization.pk,
                        "name": self.organization.name,
                        "slug": self.organization.slug,
                    },
                },
            ),
            (
                User.objects.create_superuser(
                    email="me-admin@example.com",
                    password=VALID_PASSWORD,
                    first_name="System",
                    last_name="Administrator",
                ),
                {
                    "id": None,
                    "email": "me-admin@example.com",
                    "first_name": "System",
                    "last_name": "Administrator",
                    "role": "global_admin",
                    "organization": None,
                },
            ),
        )

        for user, expected in users:
            with self.subTest(role=user.role):
                self.client.force_authenticate(user=user)
                expected["id"] = user.pk

                response = self.client.get("/api/auth/me/")

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, expected)
                self.assertNotIn("password", response.data)
                self.assertNotIn("is_superuser", response.data)

    def test_me_requires_authentication(self):
        response = self.client.get("/api/auth/me/")

        self.assertEqual(response.status_code, 401)

    def test_me_accepts_a_jwt_bearer_authorization_header(self):
        user = User.objects.create_user(
            email="me-bearer@example.com",
            password=VALID_PASSWORD,
        )
        access_token = str(RefreshToken.for_user(user).access_token)

        response = self.client.get(
            "/api/auth/me/",
            HTTP_AUTHORIZATION=f"Bearer {access_token}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], user.pk)

    def test_openapi_schema_documents_me_response(self):
        response = self.client.get("/api/schema/?format=json")

        self.assertEqual(response.status_code, 200)
        schema = response.json()
        self.assertEqual(
            schema["components"]["securitySchemes"]["BearerAuth"],
            {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
            },
        )

        protected_operation = schema["paths"]["/api/auth/me/"]["get"]
        self.assertEqual(
            protected_operation["security"],
            [{"BearerAuth": []}],
        )

        public_operation = schema["paths"]["/api/auth/login/"]["post"]
        self.assertFalse(
            any(public_operation.get("security", [])),
            "Public login must not require an authentication scheme.",
        )
