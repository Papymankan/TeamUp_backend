from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from unittest import skipUnless
from unittest.mock import patch

from django.core import mail, signing
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from .models import (
    Organization,
    SupportAccountInvitation,
    SupportAccountManagementAction,
    User,
)
from .support_invitations import hash_support_invitation_token


SUPPORT_URL = "/api/admin/support-accounts/"
SET_PASSWORD_URL = "/api/auth/support-invitations/set-password/"
VALID_PASSWORD = "Support-Onboard-Password-129!"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="https://frontend.example",
)
class SupportInvitationApiTests(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        self.organization = Organization.objects.get(slug="organization-1")
        self.admin = User.objects.create_superuser(
            email="support-invitation-admin@example.com",
            password="Admin-Password-338!",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.payload = {
            "email": "new.invited.support@example.com",
            "first_name": "Invited",
            "last_name": "Support",
            "organization": self.organization.pk,
        }

    def create_support_account(self, payload=None):
        response = self.client.post(
            SUPPORT_URL,
            payload or self.payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email=(payload or self.payload)["email"])
        return user, response

    @staticmethod
    def token_from_email(message):
        invitation_url = next(
            line
            for line in message.body.splitlines()
            if "/set-password?" in line
        )
        return parse_qs(urlsplit(invitation_url).query)["token"][0]

    def set_password(self, token, password=VALID_PASSWORD):
        return APIClient().post(
            SET_PASSWORD_URL,
            {
                "token": token,
                "password": password,
                "password_confirmation": password,
            },
            format="json",
        )

    def test_creation_sends_invitation_without_exposing_credentials(self):
        user, response = self.create_support_account()

        self.assertEqual(user.role, User.Role.ORGANIZATION_SUPPORT)
        self.assertEqual(user.organization, self.organization)
        self.assertEqual(user.approval_status, User.ApprovalStatus.APPROVED)
        self.assertTrue(user.support_account_enabled)
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(len(mail.outbox), 1)

        token = self.token_from_email(mail.outbox[0])
        invitation = SupportAccountInvitation.objects.get(support_user=user)
        self.assertEqual(
            invitation.token_hash,
            hash_support_invitation_token(token),
        )
        self.assertNotEqual(invitation.token_hash, token)
        self.assertNotIn(token, str(response.data))
        self.assertNotIn("password", response.data)
        self.assertIn(self.organization.name, mail.outbox[0].body)
        self.assertIn("۲۴ ساعت", mail.outbox[0].body)

    def test_email_failure_is_reported_and_invitation_can_be_retried(self):
        with patch(
            "apps.users.support_invitations.send_auth_email",
            return_value=False,
        ):
            response = self.client.post(
                SUPPORT_URL,
                self.payload,
                format="json",
            )

        self.assertEqual(
            response.status_code,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
        user = User.objects.get(email=self.payload["email"])
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())
        first_invitation = SupportAccountInvitation.objects.get(
            support_user=user
        )
        first_hash = first_invitation.token_hash

        retry = self.client.post(
            f"{SUPPORT_URL}{user.pk}/resend-invitation/",
            format="json",
        )

        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        first_invitation.refresh_from_db()
        self.assertNotEqual(first_invitation.token_hash, first_hash)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn(self.token_from_email(mail.outbox[0]), str(retry.data))

    def test_valid_invitation_sets_password_and_is_single_use(self):
        user, _ = self.create_support_account()
        token = self.token_from_email(mail.outbox[0])

        response = self.set_password(token)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        invitation = SupportAccountInvitation.objects.get(support_user=user)
        self.assertTrue(user.check_password(VALID_PASSWORD))
        self.assertNotEqual(user.password, VALID_PASSWORD)
        self.assertTrue(user.email_verified)
        self.assertTrue(user.is_active)
        self.assertTrue(user.support_account_enabled)
        self.assertEqual(user.approval_status, User.ApprovalStatus.APPROVED)
        self.assertEqual(user.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertIsNotNone(invitation.used_at)

        reused = self.set_password(token)
        self.assertEqual(reused.status_code, status.HTTP_400_BAD_REQUEST)
        user.refresh_from_db()
        self.assertTrue(user.check_password(VALID_PASSWORD))

    @skipUnless(
        connection.vendor == "postgresql",
        "PostgreSQL is required to exercise FOR UPDATE with a nullable join.",
    )
    def test_password_setup_succeeds_with_postgresql_row_locking(self):
        user, _ = self.create_support_account()
        token = self.token_from_email(mail.outbox[0])

        response = self.set_password(token)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertTrue(user.is_active)
        self.assertTrue(user.check_password(VALID_PASSWORD))

    def test_expired_invitation_is_rejected(self):
        user, _ = self.create_support_account()
        token = self.token_from_email(mail.outbox[0])
        SupportAccountInvitation.objects.filter(support_user=user).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        response = self.set_password(token)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        user.refresh_from_db()
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())

    def test_invalid_token_is_rejected(self):
        response = self.set_password("not-a-valid-invitation-token")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_password_validation_failure_does_not_consume_invitation(self):
        user, _ = self.create_support_account()
        token = self.token_from_email(mail.outbox[0])

        response = self.set_password(token, password="short")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        invitation = SupportAccountInvitation.objects.get(support_user=user)
        self.assertIsNone(invitation.used_at)
        user.refresh_from_db()
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())

        successful_retry = self.set_password(token)
        self.assertEqual(successful_retry.status_code, status.HTTP_200_OK)

    def test_password_setup_cannot_change_privileged_account_fields(self):
        user, _ = self.create_support_account()
        token = self.token_from_email(mail.outbox[0])

        response = APIClient().post(
            SET_PASSWORD_URL,
            {
                "token": token,
                "password": VALID_PASSWORD,
                "password_confirmation": VALID_PASSWORD,
                "role": User.Role.GLOBAL_ADMIN,
                "organization": None,
                "is_active": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        user.refresh_from_db()
        self.assertEqual(user.role, User.Role.ORGANIZATION_SUPPORT)
        self.assertEqual(user.organization, self.organization)
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)

    def test_resend_rotates_token_and_rejects_resend_after_onboarding(self):
        user, _ = self.create_support_account()
        old_token = self.token_from_email(mail.outbox[0])

        response = self.client.post(
            f"{SUPPORT_URL}{user.pk}/resend-invitation/",
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 2)
        new_token = self.token_from_email(mail.outbox[1])
        self.assertNotEqual(old_token, new_token)
        self.assertNotIn(new_token, str(response.data))
        invitation = SupportAccountInvitation.objects.get(support_user=user)
        self.assertEqual(
            invitation.token_hash,
            hash_support_invitation_token(new_token),
        )
        self.assertEqual(
            SupportAccountManagementAction.objects.filter(
                support_user=user,
                action=SupportAccountManagementAction.Action.INVITATION_RESENT,
            ).count(),
            1,
        )
        self.assertEqual(
            self.set_password(old_token).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.set_password(new_token).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.post(
                f"{SUPPORT_URL}{user.pk}/resend-invitation/",
                format="json",
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_non_admins_cannot_create_or_resend_support_invitations(self):
        user, _ = self.create_support_account()
        anonymous_client = APIClient()
        self.assertEqual(
            anonymous_client.post(SUPPORT_URL, self.payload, format="json").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            anonymous_client.post(
                f"{SUPPORT_URL}{user.pk}/resend-invitation/",
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        member = User.objects.create_user(
            email="invitation-member@example.com",
            password=VALID_PASSWORD,
        )
        non_admin_client = APIClient()
        non_admin_client.force_authenticate(member)
        self.assertEqual(
            non_admin_client.post(
                SUPPORT_URL,
                {
                    **self.payload,
                    "email": "unauthorized-support@example.com",
                },
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            non_admin_client.post(
                f"{SUPPORT_URL}{user.pk}/resend-invitation/",
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertFalse(
            User.objects.filter(email="unauthorized-support@example.com").exists()
        )

        support = User.objects.create_user(
            email="invitation-support@example.com",
            password=VALID_PASSWORD,
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization,
        )
        non_admin_client.force_authenticate(support)
        self.assertEqual(
            non_admin_client.post(
                f"{SUPPORT_URL}{user.pk}/resend-invitation/",
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_public_verification_and_resend_cannot_activate_support_accounts(self):
        user, _ = self.create_support_account()
        invitation_email_count = len(mail.outbox)

        resend = APIClient().post(
            "/api/auth/resend-verification/",
            {"email": user.email},
            format="json",
        )
        verification_token = signing.dumps(
            {"user_id": user.pk, "email": user.email},
            salt="users.email_verification",
            compress=True,
        )
        verification = APIClient().post(
            "/api/auth/verify-email/",
            {"token": verification_token},
            format="json",
        )
        password_reset = APIClient().post(
            "/api/auth/password-reset/",
            {"email": user.email},
            format="json",
        )

        self.assertEqual(resend.status_code, status.HTTP_200_OK)
        self.assertEqual(verification.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(password_reset.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), invitation_email_count)
        user.refresh_from_db()
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)

    def test_openapi_documents_public_setup_and_admin_resend_permissions(self):
        response = APIClient().get("/api/schema/?format=json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        schema = response.json()
        setup = schema["paths"][SET_PASSWORD_URL]["post"]
        self.assertFalse(any(setup.get("security", [])))
        self.assertEqual(
            set(
                schema["components"]["schemas"][
                    setup["requestBody"]["content"]["application/json"]["schema"][
                        "$ref"
                    ].rsplit("/", 1)[-1]
                ]["properties"]
            ),
            {"token", "password", "password_confirmation"},
        )

        resend = schema["paths"][
            "/api/admin/support-accounts/{id}/resend-invitation/"
        ]["post"]
        self.assertEqual(resend["security"], [{"BearerAuth": []}])
