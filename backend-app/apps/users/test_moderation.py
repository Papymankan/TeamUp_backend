from datetime import timedelta

from django.contrib.auth.tokens import default_token_generator
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from unittest.mock import patch
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.applications.models import Application
from apps.opportunities.models import (
    Opportunity,
    OpportunityModerationAction,
)
from apps.notifications.models import Notification
from apps.users.models import (
    Organization,
    PortfolioItem,
    User,
    UserModerationAction,
)
from apps.users.serializers import AccountSerializer
from apps.users.admin import UserAdmin


VALID_PASSWORD = "StrongPassword123!"


class ModerationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.organization_1 = Organization.objects.get(slug="organization-1")
        self.organization_2 = Organization.objects.get(slug="organization-2")

        self.support_1 = User.objects.create_user(
            email="moderation-support-1@example.com",
            password=VALID_PASSWORD,
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        self.support_2 = User.objects.create_user(
            email="moderation-support-2@example.com",
            password=VALID_PASSWORD,
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_2,
        )
        self.member_1 = User.objects.create_user(
            email="moderation-member-1@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_1,
        )
        self.member_2 = User.objects.create_user(
            email="moderation-member-2@example.com",
            password=VALID_PASSWORD,
            organization=self.organization_2,
        )
        self.global_admin = User.objects.create_superuser(
            email="moderation-global@example.com",
            password=VALID_PASSWORD,
        )

        self.opportunity_1 = Opportunity.objects.create(
            owner=self.member_1,
            organization=self.organization_1,
            title="Moderated opportunity",
            category=PortfolioItem.ItemType.PROJECT,
            weekly_time_commitment_hours="4.00",
            status=Opportunity.Status.PUBLISHED,
        )
        self.opportunity_2 = Opportunity.objects.create(
            owner=self.member_2,
            organization=self.organization_2,
            title="Other organization opportunity",
            category=PortfolioItem.ItemType.PROJECT,
            weekly_time_commitment_hours="4.00",
            status=Opportunity.Status.PUBLISHED,
        )

    def test_support_suspends_member_in_its_organization(self):
        expires = timezone.now() + timedelta(hours=2)
        self.client.force_authenticate(self.support_1)
        response = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {
                "reason": "Temporary review",
                "suspended_until": expires.isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.member_1.refresh_from_db()
        self.assertEqual(
            self.member_1.moderation_status,
            User.ModerationStatus.SUSPENDED,
        )
        self.assertFalse(self.member_1.is_active)
        self.assertTrue(
            UserModerationAction.objects.filter(
                target=self.member_1,
                action=UserModerationAction.Action.SUSPEND,
            ).exists()
        )
        action = UserModerationAction.objects.get(target=self.member_1)
        self.assertEqual(action.actor, self.support_1)
        self.assertEqual(action.organization, self.organization_1)
        self.assertEqual(action.reason, "Temporary review")
        self.assertEqual(action.suspension_until, expires)
        self.assertIsNotNone(action.created_at)

        repeated = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {
                "reason": "Duplicate action",
                "suspended_until": (
                    timezone.now() + timedelta(hours=3)
                ).isoformat(),
            },
            format="json",
        )
        self.assertEqual(repeated.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            UserModerationAction.objects.filter(target=self.member_1).count(),
            1,
        )

    def test_support_cannot_suspend_cross_org_support_or_global_admin(self):
        self.client.force_authenticate(self.support_1)

        cross_org = self.client.post(
            f"/api/support/users/{self.member_2.pk}/suspend/",
            {
                "reason": "Invalid scope",
                "suspended_until": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
            format="json",
        )
        support = self.client.post(
            f"/api/support/users/{self.support_2.pk}/suspend/",
            {
                "reason": "Invalid target",
                "suspended_until": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
            format="json",
        )
        global_admin = self.client.post(
            f"/api/support/users/{self.global_admin.pk}/suspend/",
            {
                "reason": "Invalid target",
                "suspended_until": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(cross_org.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(support.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(global_admin.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(UserModerationAction.objects.exists())

    def test_support_cannot_ban_but_global_admin_can(self):
        self.client.force_authenticate(self.support_1)
        forbidden = self.client.post(
            f"/api/support/users/{self.member_1.pk}/ban/",
            {"reason": "Unsupported action"},
            format="json",
        )
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(UserModerationAction.objects.exists())

        self.client.force_authenticate(self.global_admin)
        allowed = self.client.post(
            f"/api/support/users/{self.member_2.pk}/ban/",
            {"reason": "Permanent policy violation"},
            format="json",
        )
        self.assertEqual(allowed.status_code, status.HTTP_200_OK)
        self.member_2.refresh_from_db()
        self.assertEqual(
            self.member_2.moderation_status,
            User.ModerationStatus.BANNED,
        )
        self.assertFalse(self.member_2.is_active)

    def test_ban_unban_revokes_old_tokens_and_allows_new_login(self):
        self.member_1.email_verified = True
        self.member_1.approval_status = User.ApprovalStatus.APPROVED
        self.member_1.save()
        login_client = APIClient()
        credentials = {"email": self.member_1.email, "password": VALID_PASSWORD}
        login = login_client.post("/api/auth/login/", credentials, format="json")
        self.assertEqual(login.status_code, 200)
        old_access, old_refresh = login.data["access"], login.data["refresh"]
        other_login = login_client.post("/api/auth/login/", {"email": self.member_2.email, "password": VALID_PASSWORD}, format="json")
        self.assertEqual(other_login.status_code, 200)
        self.client.force_authenticate(self.global_admin)
        ban = self.client.post(f"/api/support/users/{self.member_1.pk}/ban/", {"reason": "Policy"}, format="json")
        self.assertEqual(ban.status_code, 200)
        self.assertEqual(login_client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {other_login.data['access']}").status_code, 200)
        self.assertEqual(login_client.post("/api/auth/token/refresh/", {"refresh": other_login.data["refresh"]}, format="json").status_code, 200)
        banned_login = login_client.post("/api/auth/login/", credentials, format="json")
        self.assertEqual(banned_login.status_code, 400)
        self.assertEqual(banned_login.data["code"], "account_banned")
        self.assertNotIn("access", banned_login.data)
        wrong = login_client.post("/api/auth/login/", {**credentials, "password": "wrong"}, format="json")
        self.assertEqual(wrong.status_code, 400)
        self.assertNotEqual(getattr(wrong, "data", {}).get("code"), "account_banned")
        self.assertEqual(login_client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {old_access}").status_code, 401)
        self.assertEqual(login_client.post("/api/auth/token/refresh/", {"refresh": old_refresh}, format="json").status_code, 401)
        unban = self.client.post(f"/api/support/users/{self.member_1.pk}/unban/", {"reason": "Reviewed"}, format="json")
        self.assertEqual(unban.status_code, 200)
        self.assertEqual(login_client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {old_access}").status_code, 401)
        self.assertEqual(login_client.post("/api/auth/token/refresh/", {"refresh": old_refresh}, format="json").status_code, 401)
        fresh = login_client.post("/api/auth/login/", credentials, format="json")
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(login_client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {fresh.data['access']}").status_code, 200)
        self.assertTrue(UserModerationAction.objects.filter(target=self.member_1, action="unban", reason="Reviewed").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.member_1, event_type="account_banned").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.member_1, event_type="account_unbanned").exists())

    def test_unban_permissions_validation_and_eligibility(self):
        self.client.force_authenticate(self.support_1)
        for target in (self.member_1, self.member_2):
            response = self.client.post(f"/api/support/users/{target.pk}/unban/", {"reason": "Review"}, format="json")
            self.assertEqual(response.status_code, 403)
        self.client.force_authenticate(self.global_admin)
        url = f"/api/support/users/{self.member_1.pk}/unban/"
        self.assertEqual(self.client.post(url, {"reason": "Review"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(f"/api/support/users/{self.support_1.pk}/unban/", {"reason": "Review"}, format="json").status_code, 404)
        self.member_1.approval_status = User.ApprovalStatus.PENDING
        self.member_1.save(update_fields=["approval_status"])
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_1.pk}/ban/", {"reason": "Review"}, format="json").status_code, 200)
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"reason": "Review"}, format="json").status_code, 200)
        self.member_1.refresh_from_db()
        self.assertFalse(self.member_1.is_active)

    def test_admin_and_support_suspension_scopes(self):
        expires = (timezone.now() + timedelta(hours=1)).isoformat()
        body = {"reason": "Review", "suspended_until": expires}
        self.client.force_authenticate(self.global_admin)
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_2.pk}/suspend/", body, format="json").status_code, 200)
        self.client.force_authenticate(self.support_1)
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_2.pk}/unsuspend/", {"reason": "Review"}, format="json").status_code, 404)
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_1.pk}/suspend/", body, format="json").status_code, 200)
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_1.pk}/unsuspend/", {"reason": "Review"}, format="json").status_code, 200)
        self.client.force_authenticate(self.global_admin)
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_2.pk}/unsuspend/", {"reason": "Review"}, format="json").status_code, 200)

    def test_suspension_permanently_revokes_tokens_after_expiry_or_unsuspend(self):
        for actor, automatic in ((self.support_1, True), (self.global_admin, False)):
            with self.subTest(actor=actor.role, automatic=automatic):
                user = User.objects.create_user(
                    email=f"suspension-{actor.role}@example.com", password=VALID_PASSWORD,
                    organization=self.organization_1,
                )
                client = APIClient()
                credentials = {"email": user.email, "password": VALID_PASSWORD}
                login = client.post("/api/auth/login/", credentials, format="json")
                self.assertEqual(login.status_code, 200)
                access, refresh = login.data["access"], login.data["refresh"]
                other = client.post("/api/auth/login/", {"email": self.member_2.email, "password": VALID_PASSWORD}, format="json")
                self.client.force_authenticate(actor)
                url = f"/api/support/users/{user.pk}/suspend/"
                payload = {"reason": "Temporary", "suspended_until": (timezone.now() + timedelta(hours=1)).isoformat()}
                self.assertEqual(self.client.post(url, payload, format="json").status_code, 200)
                user.refresh_from_db()
                self.assertEqual(user.token_version, 1)
                self.assertEqual(self.client.post(url, payload, format="json").status_code, 400)
                user.refresh_from_db()
                self.assertEqual(user.token_version, 1)
                self.assertEqual(client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {access}").status_code, 401)
                self.assertEqual(client.post("/api/auth/token/refresh/", {"refresh": refresh}, format="json").status_code, 401)
                self.assertEqual(client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {other.data['access']}").status_code, 200)
                if automatic:
                    User.objects.filter(pk=user.pk).update(suspended_until=timezone.now() - timedelta(seconds=1))
                    user.refresh_from_db()
                    self.assertTrue(user.reconcile_suspension_expiration(save=True))
                else:
                    self.assertEqual(self.client.post(f"/api/support/users/{user.pk}/unsuspend/", {"reason": "Done"}, format="json").status_code, 200)
                user.refresh_from_db()
                self.assertTrue(user.is_active)
                self.assertEqual(user.token_version, 1)
                self.assertEqual(client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {access}").status_code, 401)
                self.assertEqual(client.post("/api/auth/token/refresh/", {"refresh": refresh}, format="json").status_code, 401)
                fresh = client.post("/api/auth/login/", credentials, format="json")
                self.assertEqual(fresh.status_code, 200)
                self.assertEqual(client.get("/api/account/", HTTP_AUTHORIZATION=f"Bearer {fresh.data['access']}").status_code, 200)

    def test_suspension_failure_rolls_back_version_and_state(self):
        self.client.force_authenticate(self.support_1)
        payload = {"reason": "Temporary", "suspended_until": (timezone.now() + timedelta(hours=1)).isoformat()}
        with patch("apps.users.views.create_notification", side_effect=RuntimeError("failure")):
            response = self.client.post(f"/api/support/users/{self.member_1.pk}/suspend/", payload, format="json")
        self.assertEqual(response.status_code, 500)
        self.member_1.refresh_from_db()
        self.assertEqual(self.member_1.token_version, 0)
        self.assertEqual(self.member_1.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertFalse(UserModerationAction.objects.filter(target=self.member_1).exists())
        self.assertEqual(self.client.post(f"/api/support/users/{self.member_2.pk}/suspend/", payload, format="json").status_code, 404)
        self.member_2.refresh_from_db()
        self.assertEqual(self.member_2.token_version, 0)

    def test_django_admin_suspension_increments_once(self):
        admin = UserAdmin(User, AdminSite())
        request = RequestFactory().post("/admin/")
        user = User.objects.get(pk=self.member_1.pk)
        user.moderation_status = User.ModerationStatus.SUSPENDED
        user.suspended_until = timezone.now() + timedelta(hours=1)
        admin.save_model(request, user, None, True)
        user.refresh_from_db()
        self.assertEqual(user.token_version, 1)
        admin.save_model(request, user, None, True)
        user.refresh_from_db()
        self.assertEqual(user.token_version, 1)

    def test_django_admin_expired_suspension_does_not_increment(self):
        admin = UserAdmin(User, AdminSite())
        user = User.objects.get(pk=self.member_1.pk)
        user.moderation_status = User.ModerationStatus.SUSPENDED
        user.suspended_until = timezone.now() - timedelta(hours=1)
        admin.save_model(RequestFactory().post("/admin/"), user, None, True)
        user.refresh_from_db()
        self.assertEqual(user.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertEqual(user.token_version, 0)

    def test_invalid_past_suspension_is_rejected(self):
        self.client.force_authenticate(self.support_1)
        response = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {
                "reason": "Invalid expiration",
                "suspended_until": (timezone.now() - timedelta(minutes=1)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.member_1.refresh_from_db()
        self.assertEqual(
            self.member_1.moderation_status,
            User.ModerationStatus.ACTIVE,
        )
        self.assertFalse(
            UserModerationAction.objects.filter(
                target=self.member_1
            ).exists()
        )

    def test_expired_suspension_restores_existing_eligibility(self):
        self.member_1.email_verified = True
        self.member_1.approval_status = User.ApprovalStatus.APPROVED
        self.member_1.moderation_status = User.ModerationStatus.SUSPENDED
        self.member_1.suspended_until = timezone.now() - timedelta(minutes=1)
        self.member_1.save()

        self.member_1.refresh_from_db()
        self.member_1.reconcile_suspension_expiration(save=True)
        self.member_1.refresh_from_db()
        self.assertEqual(
            self.member_1.moderation_status,
            User.ModerationStatus.ACTIVE,
        )
        self.assertTrue(self.member_1.is_active)

    def test_expired_suspension_reconciles_and_rejects_existing_access_token(self):
        refresh = RefreshToken.for_user(self.member_1)
        access = str(refresh.access_token)
        expires = timezone.now() + timedelta(hours=1)

        self.client.force_authenticate(self.support_1)
        suspended = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {"reason": "Temporary", "suspended_until": expires.isoformat()},
            format="json",
        )
        self.assertEqual(suspended.status_code, status.HTTP_200_OK)
        User.objects.filter(pk=self.member_1.pk).update(
            suspended_until=timezone.now() - timedelta(seconds=1)
        )

        jwt_client = APIClient()
        response = jwt_client.get(
            "/api/account/",
            HTTP_AUTHORIZATION=f"Bearer {access}",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.member_1.refresh_from_db()
        self.assertEqual(
            self.member_1.moderation_status,
            User.ModerationStatus.ACTIVE,
        )
        self.assertIsNone(self.member_1.suspended_until)
        self.assertTrue(self.member_1.is_active)

    def test_expired_suspension_rejects_existing_refresh_token(self):
        refresh = str(RefreshToken.for_user(self.member_1))
        expires = timezone.now() + timedelta(hours=1)

        self.client.force_authenticate(self.support_1)
        suspended = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {"reason": "Temporary", "suspended_until": expires.isoformat()},
            format="json",
        )
        self.assertEqual(suspended.status_code, status.HTTP_200_OK)
        User.objects.filter(pk=self.member_1.pk).update(
            suspended_until=timezone.now() - timedelta(seconds=1)
        )

        response = APIClient().post(
            "/api/auth/token/refresh/",
            {"refresh": refresh},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.member_1.refresh_from_db()
        self.assertTrue(self.member_1.is_active)

    def test_expired_suspension_allows_login_after_reconciliation(self):
        expires = timezone.now() + timedelta(hours=1)
        self.client.force_authenticate(self.support_1)
        suspended = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {"reason": "Temporary", "suspended_until": expires.isoformat()},
            format="json",
        )
        self.assertEqual(suspended.status_code, status.HTTP_200_OK)
        User.objects.filter(pk=self.member_1.pk).update(
            suspended_until=timezone.now() - timedelta(seconds=1)
        )

        response = APIClient().post(
            "/api/auth/login/",
            {"email": self.member_1.email, "password": VALID_PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access", response.data)
        self.member_1.refresh_from_db()
        self.assertTrue(self.member_1.is_active)

    def test_expired_suspension_does_not_activate_pending_or_rejected_users(self):
        for approval_status in (
            User.ApprovalStatus.PENDING,
            User.ApprovalStatus.REJECTED,
        ):
            with self.subTest(approval_status=approval_status):
                user = User.objects.create_user(
                    email=f"{approval_status}-expired@example.com",
                    password=VALID_PASSWORD,
                    organization=self.organization_1,
                    email_verified=True,
                    approval_status=approval_status,
                    is_active=False,
                )
                refresh = RefreshToken.for_user(user)
                access = str(refresh.access_token)
                self.client.force_authenticate(self.support_1)
                suspended = self.client.post(
                    f"/api/support/users/{user.pk}/suspend/",
                    {
                        "reason": "Temporary",
                        "suspended_until": (
                            timezone.now() + timedelta(hours=1)
                        ).isoformat(),
                    },
                    format="json",
                )
                self.assertEqual(suspended.status_code, status.HTTP_200_OK)
                User.objects.filter(pk=user.pk).update(
                    suspended_until=timezone.now() - timedelta(seconds=1)
                )

                jwt_client = APIClient()
                access_response = jwt_client.get(
                    "/api/account/",
                    HTTP_AUTHORIZATION=f"Bearer {access}",
                )
                refresh_response = APIClient().post(
                    "/api/auth/token/refresh/",
                    {"refresh": str(refresh)},
                    format="json",
                )
                self.assertEqual(
                    access_response.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                )
                self.assertEqual(
                    refresh_response.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                )
                user.refresh_from_db()
                self.assertEqual(
                    user.moderation_status,
                    User.ModerationStatus.ACTIVE,
                )
                self.assertFalse(user.is_active)

    def test_banned_user_cannot_use_preexisting_access_or_refresh_tokens(self):
        refresh = RefreshToken.for_user(self.member_1)
        access = str(refresh.access_token)
        self.client.force_authenticate(self.global_admin)
        banned = self.client.post(
            f"/api/support/users/{self.member_1.pk}/ban/",
            {"reason": "Permanent ban"},
            format="json",
        )
        self.assertEqual(banned.status_code, status.HTTP_200_OK)

        access_response = APIClient().get(
            "/api/account/",
            HTTP_AUTHORIZATION=f"Bearer {access}",
        )
        refresh_response = APIClient().post(
            "/api/auth/token/refresh/",
            {"refresh": str(refresh)},
            format="json",
        )
        self.assertEqual(access_response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(refresh_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_password_reset_does_not_restore_suspended_or_banned_accounts(self):
        for moderation_status in (
            User.ModerationStatus.SUSPENDED,
            User.ModerationStatus.BANNED,
        ):
            with self.subTest(moderation_status=moderation_status):
                user = User.objects.create_user(
                    email=f"{moderation_status}-reset@example.com",
                    password=VALID_PASSWORD,
                    organization=self.organization_1,
                )
                user.moderation_status = moderation_status
                user.suspended_until = (
                    timezone.now() + timedelta(hours=1)
                    if moderation_status == User.ModerationStatus.SUSPENDED
                    else None
                )
                user.save(update_fields=["moderation_status", "suspended_until"])
                uid = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)

                response = APIClient().post(
                    "/api/auth/password-reset/confirm/",
                    {
                        "uid": uid,
                        "token": token,
                        "new_password": "NewStrongPassword456!",
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                user.refresh_from_db()
                self.assertFalse(user.is_active)
                self.assertEqual(user.moderation_status, moderation_status)

    def test_stale_partial_user_update_cannot_undo_a_suspension(self):
        stale_user = User.objects.get(pk=self.member_1.pk)
        self.client.force_authenticate(self.support_1)
        response = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {
                "reason": "Concurrent update",
                "suspended_until": (
                    timezone.now() + timedelta(hours=1)
                ).isoformat(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        serializer = AccountSerializer(
            stale_user,
            data={"first_name": "Updated name"},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.member_1.refresh_from_db()
        self.assertEqual(
            self.member_1.moderation_status,
            User.ModerationStatus.SUSPENDED,
        )
        self.assertFalse(self.member_1.is_active)

    def test_suspension_blocks_login_refresh_and_access_token(self):
        self.member_1.moderation_status = User.ModerationStatus.SUSPENDED
        self.member_1.suspended_until = timezone.now() + timedelta(hours=1)
        self.member_1.save()
        refresh = str(RefreshToken.for_user(self.member_1))
        access = str(RefreshToken.for_user(self.member_1).access_token)

        login = self.client.post(
            "/api/auth/login/",
            {"email": self.member_1.email, "password": VALID_PASSWORD},
            format="json",
        )
        refresh_response = self.client.post(
            "/api/auth/token/refresh/",
            {"refresh": refresh},
            format="json",
        )
        account = self.client.get(
            "/api/account/",
            HTTP_AUTHORIZATION=f"Bearer {access}",
        )
        self.assertEqual(login.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(refresh_response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(account.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_support_suspends_and_restores_opportunity_in_its_org(self):
        self.client.force_authenticate(self.support_1)
        suspend = self.client.post(
            f"/api/support/opportunities/{self.opportunity_1.pk}/suspend/",
            {"reason": "Policy review"},
            format="json",
        )
        self.assertEqual(suspend.status_code, status.HTTP_200_OK)
        self.opportunity_1.refresh_from_db()
        self.assertEqual(
            self.opportunity_1.moderation_status,
            Opportunity.ModerationStatus.SUSPENDED,
        )
        self.assertTrue(
            OpportunityModerationAction.objects.filter(
                target=self.opportunity_1,
                action=OpportunityModerationAction.Action.SUSPEND,
            ).exists()
        )
        suspend_action = OpportunityModerationAction.objects.get(
            target=self.opportunity_1,
            action=OpportunityModerationAction.Action.SUSPEND,
        )
        self.assertEqual(suspend_action.actor, self.support_1)
        self.assertEqual(suspend_action.organization, self.organization_1)
        self.assertEqual(suspend_action.reason, "Policy review")
        self.assertIsNotNone(suspend_action.created_at)

        restore = self.client.post(
            f"/api/support/opportunities/{self.opportunity_1.pk}/restore/",
            {"reason": "Review complete"},
            format="json",
        )
        self.assertEqual(restore.status_code, status.HTTP_200_OK)
        self.opportunity_1.refresh_from_db()
        self.assertEqual(
            self.opportunity_1.moderation_status,
            Opportunity.ModerationStatus.NORMAL,
        )
        self.assertEqual(
            self.opportunity_1.status,
            Opportunity.Status.PUBLISHED,
        )
        self.assertIsNone(self.opportunity_1.pre_moderation_status)

    def test_opportunity_restoration_preserves_each_lifecycle_state(self):
        self.client.force_authenticate(self.support_1)
        for lifecycle_status in Opportunity.Status.values:
            with self.subTest(lifecycle_status=lifecycle_status):
                Opportunity.objects.filter(pk=self.opportunity_1.pk).update(
                    status=lifecycle_status,
                    moderation_status=Opportunity.ModerationStatus.NORMAL,
                    pre_moderation_status=None,
                )
                suspend = self.client.post(
                    f"/api/support/opportunities/{self.opportunity_1.pk}/suspend/",
                    {"reason": "State preservation"},
                    format="json",
                )
                self.assertEqual(suspend.status_code, status.HTTP_200_OK)
                self.opportunity_1.refresh_from_db()
                self.assertEqual(self.opportunity_1.status, lifecycle_status)
                self.assertEqual(
                    self.opportunity_1.pre_moderation_status,
                    lifecycle_status,
                )

                restore = self.client.post(
                    f"/api/support/opportunities/{self.opportunity_1.pk}/restore/",
                    {"reason": "State restored"},
                    format="json",
                )
                self.assertEqual(restore.status_code, status.HTTP_200_OK)
                self.opportunity_1.refresh_from_db()
                self.assertEqual(self.opportunity_1.status, lifecycle_status)
                self.assertEqual(
                    self.opportunity_1.moderation_status,
                    Opportunity.ModerationStatus.NORMAL,
                )
                self.assertIsNone(self.opportunity_1.pre_moderation_status)

        self.assertEqual(
            OpportunityModerationAction.objects.filter(
                target=self.opportunity_1,
            ).count(),
            2 * len(Opportunity.Status.values),
        )

    def test_support_cannot_suspend_other_org_opportunity(self):
        self.client.force_authenticate(self.support_1)
        response = self.client.post(
            f"/api/support/opportunities/{self.opportunity_2.pk}/suspend/",
            {"reason": "Cross-org invalid"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_invalid_opportunity_moderation_transitions_create_no_audit(self):
        self.client.force_authenticate(self.support_1)
        restore = self.client.post(
            f"/api/support/opportunities/{self.opportunity_1.pk}/restore/",
            {"reason": "Not suspended"},
            format="json",
        )
        self.assertEqual(restore.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            OpportunityModerationAction.objects.filter(
                target=self.opportunity_1
            ).exists()
        )

        suspend = self.client.post(
            f"/api/support/opportunities/{self.opportunity_1.pk}/suspend/",
            {"reason": "First suspension"},
            format="json",
        )
        repeated_suspend = self.client.post(
            f"/api/support/opportunities/{self.opportunity_1.pk}/suspend/",
            {"reason": "Duplicate suspension"},
            format="json",
        )
        self.assertEqual(suspend.status_code, status.HTTP_200_OK)
        self.assertEqual(
            repeated_suspend.status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            OpportunityModerationAction.objects.filter(
                target=self.opportunity_1
            ).count(),
            1,
        )

    def test_suspended_opportunity_disappears_and_cannot_receive_application(self):
        self.opportunity_1.moderation_status = (
            Opportunity.ModerationStatus.SUSPENDED
        )
        self.opportunity_1.moderation_reason = "Under review"
        self.opportunity_1.pre_moderation_status = Opportunity.Status.PUBLISHED
        self.opportunity_1.save()

        self.client.force_authenticate(self.member_1)
        list_response = self.client.get("/api/opportunities/")
        returned_ids = {
            item["id"] for item in list_response.data["results"]
        }
        self.assertNotIn(self.opportunity_1.pk, returned_ids)

        apply_response = self.client.post(
            f"/api/opportunities/{self.opportunity_1.pk}/apply/",
            {"message": "Try to apply"},
            format="json",
        )
        self.assertIn(
            apply_response.status_code,
            (status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND),
        )

    def test_owner_cannot_publish_suspended_opportunity(self):
        self.opportunity_1.moderation_status = (
            Opportunity.ModerationStatus.SUSPENDED
        )
        self.opportunity_1.pre_moderation_status = Opportunity.Status.PUBLISHED
        self.opportunity_1.save()

        self.client.force_authenticate(self.member_1)
        publish = self.client.post(
            f"/api/opportunities/{self.opportunity_1.pk}/publish/"
        )
        patch = self.client.patch(
            f"/api/opportunities/{self.opportunity_1.pk}/",
            {"title": "Bypass attempt"},
            format="json",
        )
        self.assertEqual(publish.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            patch.status_code,
            (status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND),
        )

    def test_support_history_is_scoped_and_members_cannot_read_it(self):
        self.client.force_authenticate(self.support_1)
        suspend = self.client.post(
            f"/api/support/users/{self.member_1.pk}/suspend/",
            {
                "reason": "History test",
                "suspended_until": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(suspend.status_code, status.HTTP_200_OK)

        history = self.client.get(
            "/api/support/users/moderation-history/"
        )
        self.assertEqual(history.status_code, status.HTTP_200_OK)
        self.assertTrue(
            any(
                item["target_user_id"] == self.member_1.pk
                for item in history.data
            )
        )
        self.assertEqual(len(history.data), 1)

        self.assertEqual(
            self.client.patch(
                "/api/support/users/moderation-history/",
                {"reason": "Tamper"},
                format="json",
            ).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.client.delete(
                "/api/support/users/moderation-history/"
            ).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

        self.client.force_authenticate(self.member_1)
        member_history = self.client.get(
            "/api/support/users/moderation-history/"
        )
        member_opportunity_history = self.client.get(
            "/api/support/opportunities/moderation-history/"
        )
        self.assertEqual(
            member_history.status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            member_opportunity_history.status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_support_and_global_admin_moderation_history_scopes(self):
        for actor, member, opportunity in (
            (self.support_1, self.member_1, self.opportunity_1),
            (self.support_2, self.member_2, self.opportunity_2),
        ):
            self.client.force_authenticate(actor)
            user_response = self.client.post(
                f"/api/support/users/{member.pk}/suspend/",
                {
                    "reason": "History scope",
                    "suspended_until": (
                        timezone.now() + timedelta(hours=1)
                    ).isoformat(),
                },
                format="json",
            )
            opportunity_response = self.client.post(
                f"/api/support/opportunities/{opportunity.pk}/suspend/",
                {"reason": "History scope"},
                format="json",
            )
            self.assertEqual(user_response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                opportunity_response.status_code,
                status.HTTP_200_OK,
            )

        self.client.force_authenticate(self.support_1)
        support_user_history = self.client.get(
            "/api/support/users/moderation-history/"
        )
        support_opportunity_history = self.client.get(
            "/api/support/opportunities/moderation-history/"
        )
        self.assertEqual(
            {item["target_user_id"] for item in support_user_history.data},
            {self.member_1.pk},
        )
        self.assertEqual(
            {
                item["target_opportunity_id"]
                for item in support_opportunity_history.data
            },
            {self.opportunity_1.pk},
        )

        self.client.force_authenticate(self.global_admin)
        global_user_history = self.client.get(
            "/api/support/users/moderation-history/"
        )
        global_opportunity_history = self.client.get(
            "/api/support/opportunities/moderation-history/"
        )
        self.assertEqual(
            {item["target_user_id"] for item in global_user_history.data},
            {self.member_1.pk, self.member_2.pk},
        )
        self.assertEqual(
            {
                item["target_opportunity_id"]
                for item in global_opportunity_history.data
            },
            {self.opportunity_1.pk, self.opportunity_2.pk},
        )

    def test_support_opportunity_inspection_is_role_restricted_and_scoped(self):
        self.client.force_authenticate(self.member_1)
        list_response = self.client.get("/api/support/opportunities/")
        detail_response = self.client.get(
            f"/api/support/opportunities/{self.opportunity_1.pk}/"
        )
        self.assertEqual(list_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(detail_response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.support_1)
        list_response = self.client.get("/api/support/opportunities/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        opportunity_ids = {
            item["id"] for item in list_response.data["results"]
        }
        self.assertIn(self.opportunity_1.pk, opportunity_ids)
        self.assertNotIn(self.opportunity_2.pk, opportunity_ids)

    def test_moderation_audit_targets_cannot_be_deleted(self):
        self.client.force_authenticate(self.support_1)
        response = self.client.post(
            f"/api/support/opportunities/{self.opportunity_1.pk}/suspend/",
            {"reason": "Retain history"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        delete_response = APIClient()
        delete_response.force_authenticate(self.member_1)
        response = delete_response.delete(
            f"/api/opportunities/{self.opportunity_1.pk}/"
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        with self.assertRaises(ProtectedError):
            self.opportunity_1.delete()

        with self.assertRaises(ProtectedError):
            self.member_1.delete()

        self.client.force_authenticate(self.global_admin)
        banned = self.client.post(
            f"/api/support/users/{self.member_2.pk}/ban/",
            {"reason": "Retain user history"},
            format="json",
        )
        self.assertEqual(banned.status_code, status.HTTP_200_OK)
        with self.assertRaises(ProtectedError):
            self.member_2.delete()
