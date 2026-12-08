from urllib.parse import parse_qs, urlsplit

from django.contrib import admin
from django.core import mail
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.applications.models import Application
from apps.opportunities.admin import OpportunityAdmin
from apps.opportunities.models import Opportunity
from apps.support.admin import (
    SupportSpecializationAdmin,
    SupportTicketAdmin,
    SupportTicketEventAdmin,
    SupportTicketMessageAdmin,
)
from apps.support.models import (
    SupportSpecialization,
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
    TicketType,
)

from .admin import OrganizationAdmin, UserAdmin
from .models import (
    Organization,
    OrganizationManagementAction,
    SupportAccountManagementAction,
    SupportAccountInvitation,
    User,
)
from .support_invitations import hash_support_invitation_token


ORG_URL = "/api/admin/organizations/"
SUPPORT_URL = "/api/admin/support-accounts/"
VALID_PASSWORD = "StrongManagementPassword123!"


class PlatformManagementApiTests(TestCase):
    def setUp(self):
        self.organization_1 = Organization.objects.get(slug="organization-1")
        self.organization_2 = Organization.objects.get(slug="organization-2")
        self.admin_user = User.objects.create_superuser(
            email="management-admin@example.com",
            password=VALID_PASSWORD,
        )
        self.support_1 = self._user(
            "management-support-1@example.com",
            User.Role.ORGANIZATION_SUPPORT,
            self.organization_1,
        )
        self.support_2 = self._user(
            "management-support-2@example.com",
            User.Role.ORGANIZATION_SUPPORT,
            self.organization_2,
        )
        self.member_1 = self._user(
            "management-member-1@example.com",
            User.Role.MEMBER,
            self.organization_1,
        )
        self.member_2 = self._user(
            "management-member-2@example.com",
            User.Role.MEMBER,
            self.organization_2,
        )
        self.pending_member = self._user(
            "management-pending@example.com",
            User.Role.MEMBER,
            self.organization_1,
        )
        self.pending_member.email_verified = False
        self.pending_member.approval_status = User.ApprovalStatus.PENDING
        self.pending_member.save(
            update_fields=("email_verified", "approval_status")
        )
        self.banned_member = self._user(
            "management-banned@example.com",
            User.Role.MEMBER,
            self.organization_1,
        )
        self.banned_member.moderation_status = User.ModerationStatus.BANNED
        self.banned_member.save(update_fields=("moderation_status",))
        self.ticket_type_1 = TicketType.objects.get(
            organization=self.organization_1,
            slug="general",
        )
        self.ticket_type_2 = TicketType.objects.get(
            organization=self.organization_2,
            slug="general",
        )
        self.client = APIClient()
        cache.clear()
        mail.outbox.clear()

    def _user(self, email, role, organization):
        return User.objects.create_user(
            email=email,
            password=VALID_PASSWORD,
            role=role,
            organization=organization,
        )

    def _admin_auth(self):
        self.client.force_authenticate(self.admin_user)

    def test_management_endpoints_require_global_admin(self):
        anonymous = APIClient()
        self.assertEqual(anonymous.get(ORG_URL).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            anonymous.get(SUPPORT_URL).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        for user in (self.support_1, self.member_1):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user)
                self.assertEqual(
                    self.client.get(ORG_URL).status_code,
                    status.HTTP_403_FORBIDDEN,
                )
                self.assertEqual(
                    self.client.get(SUPPORT_URL).status_code,
                    status.HTTP_403_FORBIDDEN,
                )

    def test_global_admin_manages_organizations_and_duplicate_slugs_fail(self):
        self._admin_auth()
        created = self.client.post(
            ORG_URL,
            {"name": "North Campus", "slug": "north-campus"},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        organization_id = created.data["id"]
        self.assertTrue(
            OrganizationManagementAction.objects.filter(
                organization_id=organization_id,
                actor=self.admin_user,
                action=OrganizationManagementAction.Action.CREATED,
            ).exists()
        )

        duplicate = self.client.post(
            ORG_URL,
            {"name": "Duplicate", "slug": "NORTH-CAMPUS"},
            format="json",
        )
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.patch(
                f"{ORG_URL}{organization_id}/",
                {"name": "North Campus Updated"},
                format="json",
            ).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.get(f"{ORG_URL}{organization_id}/").data["name"],
            "North Campus Updated",
        )
        self.assertTrue(
            OrganizationManagementAction.objects.filter(
                organization_id=organization_id,
                action=OrganizationManagementAction.Action.UPDATED,
            ).exists()
        )

    def test_organization_deactivation_preserves_records_and_blocks_member_tokens(self):
        opportunity = Opportunity.objects.create(
            owner=self.member_1,
            organization=self.organization_1,
            title="Retained opportunity",
            description="Historical record.",
            category="project",
            weekly_time_commitment_hours=2,
            status=Opportunity.Status.PUBLISHED,
        )
        application = Application.objects.create(
            opportunity=opportunity,
            applicant=self.member_2,
            message="Retain application.",
        )
        ticket = SupportTicket.objects.create(
            organization=self.organization_1,
            ticket_type=self.ticket_type_1,
            created_by=self.member_1,
            subject="Retained ticket",
            description="Historical support record.",
        )
        message = SupportTicketMessage.objects.create(
            ticket=ticket,
            sender=self.member_1,
            message="Retain message.",
        )
        access = str(RefreshToken.for_user(self.member_1).access_token)
        refresh = str(RefreshToken.for_user(self.member_1))
        self._admin_auth()
        token_client = APIClient()

        response = self.client.post(
            f"{ORG_URL}{self.organization_1.pk}/deactivate/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.member_1.refresh_from_db()
        self.support_1.refresh_from_db()
        self.pending_member.refresh_from_db()
        self.banned_member.refresh_from_db()
        self.assertFalse(self.member_1.is_active)
        self.assertFalse(self.support_1.is_active)
        self.assertFalse(self.pending_member.is_active)
        self.assertFalse(self.banned_member.is_active)
        self.assertTrue(Organization.objects.filter(pk=self.organization_1.pk).exists())
        self.assertTrue(Opportunity.objects.filter(pk=opportunity.pk).exists())
        self.assertTrue(Application.objects.filter(pk=application.pk).exists())
        self.assertTrue(SupportTicket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(SupportTicketMessage.objects.filter(pk=message.pk).exists())
        self.assertEqual(
            token_client.get(
                "/api/account/",
                HTTP_AUTHORIZATION=f"Bearer {access}",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            token_client.post(
                "/api/auth/token/refresh/",
                {"refresh": refresh},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        reactivated = self.client.post(
            f"{ORG_URL}{self.organization_1.pk}/activate/"
        )
        self.assertEqual(reactivated.status_code, status.HTTP_200_OK)
        self.member_1.refresh_from_db()
        self.pending_member.refresh_from_db()
        self.banned_member.refresh_from_db()
        self.assertTrue(self.member_1.is_active)
        self.assertFalse(self.pending_member.is_active)
        self.assertFalse(self.banned_member.is_active)
        self.assertTrue(
            OrganizationManagementAction.objects.filter(
                organization=self.organization_1,
                action=OrganizationManagementAction.Action.DEACTIVATED,
            ).exists()
        )

    def test_inactive_organization_cannot_be_chosen_for_registration(self):
        self.organization_2.is_active = False
        self.organization_2.save(update_fields=("is_active",))
        response = self.client.post(
            "/api/auth/register/",
            {
                "email": "inactive-org-registration@example.com",
                "password": "RegistrationPassword123!",
                "first_name": "Inactive",
                "last_name": "Organization",
                "organization": self.organization_2.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            User.objects.filter(
                email="inactive-org-registration@example.com"
            ).exists()
        )

    @override_settings(FRONTEND_URL="https://frontend.example")
    def test_global_admin_creates_support_account_with_invitation_onboarding(self):
        self._admin_auth()
        payload = {
            "email": "new-support@example.com",
            "first_name": "New",
            "last_name": "Support",
            "organization": self.organization_1.pk,
        }
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            response = self.client.post(
                SUPPORT_URL,
                payload,
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="new-support@example.com")
        self.assertEqual(user.role, User.Role.ORGANIZATION_SUPPORT)
        self.assertEqual(user.organization, self.organization_1)
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("password", response.data)
        self.assertNotIn("password_hash", response.data)
        invitation_url = next(
            line
            for line in mail.outbox[0].body.splitlines()
            if "/set-password?" in line
        )
        invitation_token = parse_qs(urlsplit(invitation_url).query)["token"][0]
        self.assertNotIn(invitation_token, str(response.data))
        invitation = SupportAccountInvitation.objects.get(support_user=user)
        self.assertEqual(
            invitation.token_hash,
            hash_support_invitation_token(invitation_token),
        )
        self.assertNotEqual(invitation.token_hash, invitation_token)
        self.assertIn(self.organization_1.name, mail.outbox[0].body)
        self.assertIn("۲۴ ساعت", mail.outbox[0].body)
        self.assertEqual(response.data["role"], User.Role.ORGANIZATION_SUPPORT)
        self.assertTrue(
            SupportAccountManagementAction.objects.filter(
                support_user=user,
                actor=self.admin_user,
                action=SupportAccountManagementAction.Action.CREATED,
            ).exists()
        )

        setup_password = "Support-Onboard-Password-129!"
        setup = APIClient().post(
            "/api/auth/support-invitations/set-password/",
            {
                "token": invitation_token,
                "password": setup_password,
                "password_confirmation": setup_password,
            },
            format="json",
        )
        self.assertEqual(setup.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        invitation.refresh_from_db()
        self.assertTrue(user.check_password(setup_password))
        self.assertTrue(user.email_verified)
        self.assertTrue(user.is_active)
        self.assertTrue(user.support_account_enabled)
        self.assertEqual(user.approval_status, User.ApprovalStatus.APPROVED)
        self.assertEqual(user.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertIsNotNone(invitation.used_at)

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            reset = APIClient().post(
                "/api/auth/password-reset/",
                {"email": user.email},
                format="json",
            )
        self.assertEqual(reset.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 2)

    def test_support_account_update_activation_and_organization_are_restricted(self):
        self._admin_auth()
        detail_url = f"{SUPPORT_URL}{self.support_1.pk}/"
        invalid = self.client.patch(
            detail_url,
            {
                "email": "changed@example.com",
                "organization": self.organization_2.pk,
                "role": User.Role.GLOBAL_ADMIN,
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        updated = self.client.patch(
            detail_url,
            {"first_name": "Updated"},
            format="json",
        )
        self.assertEqual(updated.status_code, status.HTTP_200_OK)
        self.support_1.refresh_from_db()
        self.assertEqual(self.support_1.first_name, "Updated")
        self.assertEqual(self.support_1.organization, self.organization_1)

        deactivated = self.client.post(f"{detail_url}deactivate/")
        self.assertEqual(deactivated.status_code, status.HTTP_200_OK)
        self.support_1.refresh_from_db()
        self.assertFalse(self.support_1.support_account_enabled)
        self.assertFalse(self.support_1.is_active)

        self.support_1.email_verified = False
        self.support_1.save(update_fields=("email_verified",))
        enabled_but_unverified = self.client.post(f"{detail_url}activate/")
        self.assertEqual(enabled_but_unverified.status_code, status.HTTP_200_OK)
        self.support_1.refresh_from_db()
        self.assertTrue(self.support_1.support_account_enabled)
        self.assertFalse(self.support_1.is_active)

    def test_support_deactivation_invalidates_existing_access_and_refresh_tokens(self):
        access = str(RefreshToken.for_user(self.support_1).access_token)
        refresh = str(RefreshToken.for_user(self.support_1))
        self._admin_auth()
        self.assertEqual(
            self.client.post(
                f"{SUPPORT_URL}{self.support_1.pk}/deactivate/"
            ).status_code,
            status.HTTP_200_OK,
        )

        token_client = APIClient()
        self.assertEqual(
            token_client.get(
                "/api/account/",
                HTTP_AUTHORIZATION=f"Bearer {access}",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            token_client.post(
                "/api/auth/token/refresh/",
                {"refresh": refresh},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_support_creation_rejects_inactive_organization(self):
        self.organization_1.is_active = False
        self.organization_1.save(update_fields=("is_active",))
        self._admin_auth()
        response = self.client.post(
            SUPPORT_URL,
            {
                "email": "inactive-org-support@example.com",
                "first_name": "Inactive",
                "last_name": "Support",
                "organization": self.organization_1.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            User.objects.filter(email="inactive-org-support@example.com").exists()
        )

    def test_specialization_management_validates_tenant_duplicates_and_assignments(self):
        self._admin_auth()
        endpoint = f"{SUPPORT_URL}{self.support_1.pk}/specializations/"
        wrong_org = self.client.post(
            endpoint,
            {"ticket_type": self.ticket_type_2.pk},
            format="json",
        )
        self.assertEqual(wrong_org.status_code, status.HTTP_400_BAD_REQUEST)

        assigned = self.client.post(
            endpoint,
            {"ticket_type": self.ticket_type_1.pk},
            format="json",
        )
        self.assertEqual(assigned.status_code, status.HTTP_201_CREATED)
        duplicate = self.client.post(
            endpoint,
            {"ticket_type": self.ticket_type_1.pk},
            format="json",
        )
        self.assertEqual(duplicate.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(endpoint).data[0]["ticket_type"]["id"],
            self.ticket_type_1.pk,
        )

        ticket = SupportTicket.objects.create(
            organization=self.organization_1,
            ticket_type=self.ticket_type_1,
            created_by=self.member_1,
            assigned_to=self.support_1,
            subject="Assigned ticket must be retained",
            description="The specialization cannot be removed yet.",
        )
        message = SupportTicketMessage.objects.create(
            ticket=ticket,
            sender=self.member_1,
            message="History remains.",
        )
        blocked = self.client.delete(
            f"{endpoint}{self.ticket_type_1.pk}/"
        )
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(SupportTicket.objects.filter(pk=ticket.pk).exists())

        ticket.assigned_to = None
        ticket.save(update_fields=("assigned_to", "updated_at"))
        removed = self.client.delete(f"{endpoint}{self.ticket_type_1.pk}/")
        self.assertEqual(removed.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(SupportTicket.objects.filter(pk=ticket.pk).exists())
        self.assertTrue(SupportTicketMessage.objects.filter(pk=message.pk).exists())
        self.assertTrue(
            SupportAccountManagementAction.objects.filter(
                support_user=self.support_1,
                ticket_type=self.ticket_type_1,
                action=SupportAccountManagementAction.Action.SPECIALIZATION_REMOVED,
            ).exists()
        )

    def test_support_account_creation_rejects_role_injection(self):
        self._admin_auth()
        response = self.client.post(
            SUPPORT_URL,
            {
                "email": "role-injection@example.com",
                "first_name": "Role",
                "last_name": "Injection",
                "organization": self.organization_1.pk,
                "role": User.Role.GLOBAL_ADMIN,
                "is_superuser": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(email="role-injection@example.com").exists())

    def test_support_staff_cannot_use_privileged_django_admin_models(self):
        self.support_1.is_staff = True
        self.support_1.is_superuser = True
        self.support_1.save(update_fields=("is_staff", "is_superuser"))
        request = RequestFactory().get("/admin/")
        request.user = self.support_1

        admin_checks = (
            (OrganizationAdmin(Organization, admin.site), self.organization_1),
            (UserAdmin(User, admin.site), self.support_1),
            (OpportunityAdmin(Opportunity, admin.site), None),
            (SupportSpecializationAdmin(SupportSpecialization, admin.site), None),
        )
        for model_admin, obj in admin_checks:
            with self.subTest(model=model_admin.model.__name__):
                self.assertFalse(model_admin.has_module_permission(request))
                self.assertFalse(model_admin.has_view_permission(request, obj))
                self.assertFalse(model_admin.has_add_permission(request))
                self.assertFalse(model_admin.has_change_permission(request, obj))
                self.assertFalse(model_admin.has_delete_permission(request, obj))

    def test_support_admin_ticket_messages_and_events_are_specialization_scoped(self):
        self.support_1.is_staff = True
        self.support_1.is_superuser = True
        self.support_1.save(update_fields=("is_staff", "is_superuser"))
        SupportSpecialization.objects.create(
            support_user=self.support_1,
            ticket_type=self.ticket_type_1,
        )
        visible_ticket = SupportTicket.objects.create(
            organization=self.organization_1,
            ticket_type=self.ticket_type_1,
            created_by=self.member_1,
            subject="Visible specialized ticket",
            description="Visible.",
        )
        hidden_ticket = SupportTicket.objects.create(
            organization=self.organization_2,
            ticket_type=self.ticket_type_2,
            created_by=self.member_2,
            subject="Hidden other-organization ticket",
            description="Hidden.",
        )
        unspecialized_type = TicketType.objects.create(
            organization=self.organization_1,
            name="Unassigned specialization",
            slug="unassigned-specialization",
        )
        unspecialized_ticket = SupportTicket.objects.create(
            organization=self.organization_1,
            ticket_type=unspecialized_type,
            created_by=self.member_1,
            subject="Hidden unspecialized ticket",
            description="Hidden.",
        )
        visible_message = SupportTicketMessage.objects.create(
            ticket=visible_ticket,
            sender=self.member_1,
            message="Visible message.",
        )
        hidden_message = SupportTicketMessage.objects.create(
            ticket=hidden_ticket,
            sender=self.member_2,
            message="Hidden message.",
        )
        visible_event = SupportTicketEvent.objects.create(
            ticket=visible_ticket,
            actor=self.member_1,
            event_type=SupportTicketEvent.EventType.CREATED,
            description="Visible event.",
        )
        hidden_event = SupportTicketEvent.objects.create(
            ticket=hidden_ticket,
            actor=self.member_2,
            event_type=SupportTicketEvent.EventType.CREATED,
            description="Hidden event.",
        )
        request = RequestFactory().get("/admin/")
        request.user = self.support_1

        visible_tickets = SupportTicketAdmin(
            SupportTicket, admin.site
        ).get_queryset(request)
        visible_messages = SupportTicketMessageAdmin(
            SupportTicketMessage, admin.site
        ).get_queryset(request)
        visible_events = SupportTicketEventAdmin(
            SupportTicketEvent, admin.site
        ).get_queryset(request)

        self.assertEqual(list(visible_tickets), [visible_ticket])
        self.assertEqual(list(visible_messages), [visible_message])
        self.assertEqual(list(visible_events), [visible_event])
        self.assertNotIn(hidden_ticket, visible_tickets)
        self.assertNotIn(unspecialized_ticket, visible_tickets)
        self.assertNotIn(hidden_message, visible_messages)
        self.assertNotIn(hidden_event, visible_events)

