from datetime import timedelta

from django.core import mail, signing
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.users.models import Organization, Profile, User


REGISTER_URL = "/api/auth/register/"
VERIFY_URL = "/api/auth/verify-email/"
LOGIN_URL = "/api/auth/login/"
REFRESH_URL = "/api/auth/token/refresh/"
ORGANIZATIONS_URL = "/api/organizations/"
SUPPORT_LIST_URL = "/api/support/registrations/"
VALID_PASSWORD = "StrongPassword123!"
EMAIL_VERIFICATION_SALT = "users.email_verification"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="http://localhost:5173",
)
class RegistrationApprovalTests(TestCase):
    def setUp(self):
        mail.outbox.clear()
        self.client = APIClient()
        self.organization_1 = Organization.objects.get(slug="organization-1")
        self.organization_2 = Organization.objects.get(slug="organization-2")
        self.organization_2.is_active = False
        self.organization_2.save(update_fields=["is_active", "updated_at"])

        self.support = User.objects.create_user(
            email="support-stage4@example.com",
            password=VALID_PASSWORD,
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        self.global_admin = User.objects.create_superuser(
            email="global-stage4@example.com",
            password=VALID_PASSWORD,
        )

    def registration_payload(self, **changes):
        payload = {
            "email": "new-member@example.com",
            "password": VALID_PASSWORD,
            "first_name": "New",
            "last_name": "Member",
            "organization": self.organization_1.pk,
        }
        payload.update(changes)
        return payload

    def verify_user(self, user):
        token = signing.dumps(
            {"user_id": user.pk, "email": user.email},
            salt=EMAIL_VERIFICATION_SALT,
            compress=True,
        )
        return self.client.post(
            VERIFY_URL,
            {"token": token},
            format="json",
        )

    def test_organization_discovery_is_public_and_only_active(self):
        response = self.client.get(ORGANIZATIONS_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        slugs = {item["slug"] for item in response.data}
        self.assertIn("organization-1", slugs)
        self.assertNotIn("organization-2", slugs)

    def test_organization_discovery_rejects_anonymous_modification(self):
        response = self.client.post(
            ORGANIZATIONS_URL,
            {"name": "Created by visitor", "slug": "created-by-visitor"},
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_405_METHOD_NOT_ALLOWED, status.HTTP_401_UNAUTHORIZED),
        )

    def test_registration_requires_active_organization(self):
        missing = self.client.post(
            REGISTER_URL,
            {
                "email": "missing@example.com",
                "password": VALID_PASSWORD,
                "first_name": "Missing",
                "last_name": "Organization",
            },
            format="json",
        )
        self.assertEqual(missing.status_code, status.HTTP_400_BAD_REQUEST)

        inactive = self.client.post(
            REGISTER_URL,
            self.registration_payload(
                email="inactive-org@example.com",
                organization=self.organization_2.pk,
            ),
            format="json",
        )
        self.assertEqual(inactive.status_code, status.HTTP_400_BAD_REQUEST)

    def test_registration_rejects_removed_university_field(self):
        response = self.client.post(
            REGISTER_URL,
            self.registration_payload(university="University of Tehran"),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            User.objects.filter(email="new-member@example.com").exists()
        )

    def test_registration_starts_member_pending_unverified_inactive(self):
        response = self.client.post(
            REGISTER_URL,
            self.registration_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email="new-member@example.com")
        self.assertEqual(user.organization, self.organization_1)
        self.assertEqual(user.role, User.Role.MEMBER)
        self.assertEqual(
            user.approval_status,
            User.ApprovalStatus.PENDING,
        )
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)

    def test_registration_rejects_privileged_fields(self):
        response = self.client.post(
            REGISTER_URL,
            self.registration_payload(
                role="global_admin",
                is_staff=True,
                is_superuser=True,
                approval_status="approved",
                email_verified=True,
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            User.objects.filter(email="new-member@example.com").exists()
        )

    def test_verification_pending_does_not_activate_but_approved_does(self):
        response = self.client.post(
            REGISTER_URL,
            self.registration_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="new-member@example.com")

        verification = self.verify_user(user)
        self.assertEqual(verification.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertFalse(user.is_active)
        self.assertEqual(
            user.approval_status,
            User.ApprovalStatus.PENDING,
        )

        self.client.force_authenticate(self.support)
        approval = self.client.post(
            f"/api/support/registrations/{user.pk}/approve/",
            {},
            format="json",
        )
        self.assertEqual(approval.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(
            user.approval_status,
            User.ApprovalStatus.APPROVED,
        )
        self.assertEqual(user.reviewed_by, self.support)
        self.assertIsNotNone(user.reviewed_at)

    def test_verification_activates_account_if_already_approved(self):
        user = User.objects.create_user(
            email="approved-unverified@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            role=User.Role.MEMBER,
            email_verified=False,
            approval_status=User.ApprovalStatus.APPROVED,
            is_active=False,
        )

        response = self.verify_user(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertTrue(user.is_active)

    def test_rejected_user_cannot_become_active_through_verification(self):
        user = User.objects.create_user(
            email="rejected@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            role=User.Role.MEMBER,
            email_verified=False,
            approval_status=User.ApprovalStatus.REJECTED,
            is_active=False,
        )

        response = self.verify_user(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertFalse(user.is_active)
        self.assertEqual(
            user.approval_status,
            User.ApprovalStatus.REJECTED,
        )

    def test_support_lists_only_pending_own_organization_registrations(self):
        own = self.client.post(
            REGISTER_URL,
            self.registration_payload(),
            format="json",
        )
        self.assertEqual(own.status_code, status.HTTP_201_CREATED)
        own_user = User.objects.get(email="new-member@example.com")

        other = User.objects.create_user(
            email="other-pending@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_2,
            role=User.Role.MEMBER,
            email_verified=False,
            approval_status=User.ApprovalStatus.PENDING,
            is_active=False,
        )

        self.client.force_authenticate(self.support)
        response = self.client.get(SUPPORT_LIST_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {item["id"] for item in response.data["results"]}
        self.assertIn(own_user.pk, ids)
        self.assertNotIn(other.pk, ids)

        detail = self.client.get(
            f"/api/support/registrations/{other.pk}/"
        )
        self.assertEqual(detail.status_code, status.HTTP_404_NOT_FOUND)

    def test_support_can_approve_and_reject_only_pending_members(self):
        user = User.objects.create_user(
            email="support-action@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            role=User.Role.MEMBER,
            email_verified=True,
            approval_status=User.ApprovalStatus.PENDING,
            is_active=False,
        )

        self.client.force_authenticate(self.support)
        approve = self.client.post(
            f"/api/support/registrations/{user.pk}/approve/",
            {},
            format="json",
        )
        self.assertEqual(approve.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertTrue(user.is_active)

        retry = self.client.post(
            f"/api/support/registrations/{user.pk}/reject/",
            {"rejection_reason": "Should not be accepted"},
            format="json",
        )
        self.assertEqual(retry.status_code, status.HTTP_404_NOT_FOUND)

        rejected = User.objects.create_user(
            email="support-reject@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            role=User.Role.MEMBER,
            email_verified=False,
            approval_status=User.ApprovalStatus.PENDING,
            is_active=False,
        )
        reject = self.client.post(
            f"/api/support/registrations/{rejected.pk}/reject/",
            {"rejection_reason": "Organization requirements not met"},
            format="json",
        )
        self.assertEqual(reject.status_code, status.HTTP_200_OK)
        rejected.refresh_from_db()
        self.assertFalse(rejected.is_active)
        self.assertEqual(
            rejected.approval_status,
            User.ApprovalStatus.REJECTED,
        )
        self.assertEqual(
            rejected.rejection_reason,
            "Organization requirements not met",
        )

    def test_member_cannot_access_support_registration_endpoints(self):
        member = User.objects.create_user(
            email="member-stage4@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
        )
        self.client.force_authenticate(member)
        response = self.client.get(SUPPORT_LIST_URL)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_pending_rejected_users_cannot_login_and_verified_approved_can(self):
        pending = User.objects.create_user(
            email="pending-login@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            email_verified=True,
            approval_status=User.ApprovalStatus.PENDING,
            is_active=False,
        )
        rejected = User.objects.create_user(
            email="rejected-login@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            email_verified=True,
            approval_status=User.ApprovalStatus.REJECTED,
            is_active=False,
        )

        pending_login = self.client.post(
            LOGIN_URL,
            {"email": pending.email, "password": VALID_PASSWORD},
            format="json",
        )
        rejected_login = self.client.post(
            LOGIN_URL,
            {"email": rejected.email, "password": VALID_PASSWORD},
            format="json",
        )
        self.assertEqual(pending_login.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(rejected_login.status_code, status.HTTP_400_BAD_REQUEST)

        approved = User.objects.create_user(
            email="approved-login@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            email_verified=True,
            approval_status=User.ApprovalStatus.APPROVED,
            is_active=True,
        )
        approved_login = self.client.post(
            LOGIN_URL,
            {"email": approved.email, "password": VALID_PASSWORD},
            format="json",
        )
        self.assertEqual(approved_login.status_code, status.HTTP_200_OK)
        self.assertIn("access", approved_login.data)

    def test_login_status_codes_require_correct_password(self):
        cases = (
            ("unverified", {"email_verified": False}, "email_not_verified"),
            ("pending", {"email_verified": True, "approval_status": User.ApprovalStatus.PENDING}, "approval_pending"),
            ("rejected", {"email_verified": True, "approval_status": User.ApprovalStatus.REJECTED}, "registration_rejected"),
            ("suspended", {"moderation_status": User.ModerationStatus.SUSPENDED, "suspended_until": timezone.now() + timedelta(days=1)}, "account_suspended"),
            ("banned", {"moderation_status": User.ModerationStatus.BANNED}, "account_banned"),
        )
        for name, fields, code in cases:
            with self.subTest(name=name):
                user = User.objects.create_user(email=f"status-{name}@example.com", password=VALID_PASSWORD, organization=self.organization_1, **fields)
                response = self.client.post(LOGIN_URL, {"email": user.email, "password": VALID_PASSWORD}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["code"], code)
                self.assertNotIn("access", response.data)
                self.assertNotIn("refresh", response.data)
                if name == "suspended":
                    self.assertIn("suspended_until", response.data)
                wrong = self.client.post(LOGIN_URL, {"email": user.email, "password": "wrong-password"}, format="json")
                self.assertEqual(wrong.status_code, 400)
                self.assertEqual(wrong.data["non_field_errors"], ["ایمیل یا رمز عبور نادرست است."])
                self.assertNotIn("code", wrong.data)

    def test_refresh_and_existing_access_are_rejected_after_deactivation(self):
        user = User.objects.create_user(
            email="deactivated@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
            email_verified=True,
            approval_status=User.ApprovalStatus.APPROVED,
            is_active=True,
        )
        refresh = str(RefreshToken.for_user(user))
        access = str(RefreshToken.for_user(user).access_token)

        user.email_verified = False
        user.save(update_fields=["email_verified"])

        refresh_response = self.client.post(
            REFRESH_URL,
            {"refresh": refresh},
            format="json",
        )
        self.assertEqual(
            refresh_response.status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        access_response = self.client.get(
            "/api/account/",
            HTTP_AUTHORIZATION=f"Bearer {access}",
        )
        self.assertEqual(
            access_response.status_code,
            status.HTTP_401_UNAUTHORIZED,
        )


class RegistrationApprovalMigrationTests(TransactionTestCase):
    migrate_from = [("users", "0010_user_role")]
    migrate_to = [("users", "0011_registration_approval")]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        HistoricalOrganization = old_apps.get_model("users", "Organization")
        HistoricalUser = old_apps.get_model("users", "User")
        organization = HistoricalOrganization.objects.create(
            name="Migration Organization",
            slug="migration-organization",
            is_active=True,
        )
        self.active_id = HistoricalUser.objects.create(
            email="migration-active@example.com",
            password="!",
            is_active=True,
            organization=organization,
            role="member",
        ).pk
        self.inactive_id = HistoricalUser.objects.create(
            email="migration-inactive@example.com",
            password="!",
            is_active=False,
            organization=organization,
            role="member",
        ).pk

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_active_and_inactive_users_are_backfilled(self):
        apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_to
        ).apps
        User = apps.get_model("users", "User")

        active = User.objects.get(pk=self.active_id)
        inactive = User.objects.get(pk=self.inactive_id)

        self.assertTrue(active.email_verified)
        self.assertTrue(active.is_active)
        self.assertEqual(active.approval_status, "approved")

        self.assertFalse(inactive.email_verified)
        self.assertFalse(inactive.is_active)
        self.assertEqual(inactive.approval_status, "approved")
