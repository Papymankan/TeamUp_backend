from datetime import timedelta
from smtplib import SMTPException
from unittest import skipUnless
from unittest.mock import patch

from django.core import mail
from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.users.models import Organization, User
from apps.notifications.models import Notification
from apps.notifications.services import create_notification

from .models import (
    SupportSpecialization,
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
    TicketType,
)


VALID_PASSWORD = "StrongPassword123!"
TICKETS_URL = "/api/support/tickets/"
TICKET_TYPES_URL = f"{TICKETS_URL}types/"


class SupportTicketApiTests(TestCase):
    def setUp(self):
        self.organization_1 = Organization.objects.get(slug="organization-1")
        self.organization_2 = Organization.objects.get(slug="organization-2")
        self.general_type_1 = TicketType.objects.get(
            organization=self.organization_1,
            slug="general",
        )
        self.account_type_1 = TicketType.objects.get(
            organization=self.organization_1,
            slug="account",
        )
        self.general_type_2 = TicketType.objects.get(
            organization=self.organization_2,
            slug="general",
        )
        self.member_1 = self._user(
            "ticket-member-1@example.com",
            organization=self.organization_1,
        )
        self.member_1_other = self._user(
            "ticket-member-1-other@example.com",
            organization=self.organization_1,
        )
        self.member_2 = self._user(
            "ticket-member-2@example.com",
            organization=self.organization_2,
        )
        self.support_1 = self._user(
            "ticket-support-1@example.com",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        self.support_1_other = self._user(
            "ticket-support-1-other@example.com",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        self.support_2 = self._user(
            "ticket-support-2@example.com",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_2,
        )
        self.global_admin = User.objects.create_superuser(
            email="ticket-global@example.com",
            password=VALID_PASSWORD,
        )
        SupportSpecialization.objects.create(
            support_user=self.support_1,
            ticket_type=self.general_type_1,
        )
        for ticket_type in (self.general_type_1, self.account_type_1):
            SupportSpecialization.objects.create(
                support_user=self.support_1_other,
                ticket_type=ticket_type,
            )
        SupportSpecialization.objects.create(
            support_user=self.support_2,
            ticket_type=self.general_type_2,
        )
        self.client = APIClient()

        self.ticket_1 = self._ticket(self.member_1, "Own organization ticket")
        self.ticket_1_other = self._ticket(
            self.member_1_other,
            "Other member ticket",
        )
        self.ticket_2 = self._ticket(self.member_2, "Other organization ticket")

    def _user(self, email, role=User.Role.MEMBER, organization=None):
        return User.objects.create_user(
            email=email,
            password=VALID_PASSWORD,
            role=role,
            organization=organization,
        )

    def _ticket(self, creator, subject, **fields):
        fields.setdefault(
            "ticket_type",
            (
                self.general_type_1
                if creator.organization_id == self.organization_1.pk
                else self.general_type_2
            ),
        )
        return SupportTicket.objects.create(
            organization=creator.organization,
            created_by=creator,
            subject=subject,
            description="A detailed support request.",
            **fields,
        )

    def _authenticate(self, user):
        self.client.force_authenticate(user=user)

    def test_member_creates_ticket_with_server_owned_fields_and_scoped_email(self):
        self._authenticate(self.member_1)
        User.objects.filter(pk=self.support_1_other.pk).update(
            moderation_status=User.ModerationStatus.SUSPENDED,
            suspended_until=timezone.now() + timedelta(hours=1),
            is_active=False,
        )
        payload = {
            "subject": "Unable to access my account",
            "ticket_type": self.general_type_1.pk,
            "description": "I cannot access my account after verification.",
        }

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(TICKETS_URL, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        ticket = SupportTicket.objects.get(pk=response.data["id"])
        self.assertEqual(ticket.organization, self.organization_1)
        self.assertEqual(ticket.created_by, self.member_1)
        self.assertIsNone(ticket.assigned_to)
        self.assertEqual(ticket.priority, SupportTicket.Priority.NORMAL)
        self.assertEqual(ticket.status, SupportTicket.Status.OPEN)
        self.assertIsNotNone(ticket.created_at)
        self.assertEqual(
            list(ticket.events.values_list("event_type", flat=True)),
            [SupportTicketEvent.EventType.CREATED],
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.support_1.email])
        self.assertNotIn(self.support_2.email, mail.outbox[0].to)
        notification = Notification.objects.get(
            recipient=self.support_1,
            event_type="ticket_created",
        )
        self.assertEqual(
            notification.action,
            {
                "type": "navigate",
                "target_type": "ticket",
                "target_id": ticket.pk,
            },
        )

    def test_creation_rejects_privileged_fields_and_invalid_content(self):
        self._authenticate(self.member_1)
        privileged_payload = {
            "subject": "A ticket",
            "ticket_type": self.general_type_1.pk,
            "description": "Description",
            "organization": self.organization_2.pk,
            "created_by": self.member_1_other.pk,
            "assigned_to": self.support_1.pk,
            "status": SupportTicket.Status.CLOSED,
            "priority": SupportTicket.Priority.URGENT,
            "resolved_at": timezone.now().isoformat(),
            "closed_at": timezone.now().isoformat(),
        }
        response = self.client.post(
            TICKETS_URL,
            privileged_payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(SupportTicket.objects.filter(subject="A ticket").exists())

        for invalid_payload in (
            {
                "subject": "Invalid type",
                "ticket_type": 999999,
                "description": "Valid",
            },
            {
                "subject": " ",
                "ticket_type": self.general_type_1.pk,
                "description": "Valid",
            },
            {
                "subject": "Valid",
                "ticket_type": self.general_type_1.pk,
                "description": " \n ",
            },
            {
                "subject": "Category cannot be sent",
                "category": "general",
                "ticket_type": self.general_type_1.pk,
                "description": "Valid",
            },
        ):
            with self.subTest(payload=invalid_payload):
                invalid_response = self.client.post(
                    TICKETS_URL,
                    invalid_payload,
                    format="json",
                )
                self.assertEqual(
                    invalid_response.status_code,
                    status.HTTP_400_BAD_REQUEST,
                )

    def test_only_members_can_create_and_anonymous_users_cannot_access_tickets(self):
        anonymous = APIClient()
        self.assertEqual(
            anonymous.get(TICKETS_URL).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            anonymous.post(
                TICKETS_URL,
                {"subject": "A", "description": "B"},
                format="json",
            ).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        for user in (self.support_1, self.global_admin):
            with self.subTest(role=user.role):
                self._authenticate(user)
                response = self.client.post(
                    TICKETS_URL,
                    {
                        "subject": "Not a member ticket",
                        "ticket_type": self.general_type_1.pk,
                        "description": "Must be rejected.",
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_inactive_account_states_cannot_authenticate_to_ticket_endpoints(self):
        suspended = self.member_1
        suspended.moderation_status = User.ModerationStatus.SUSPENDED
        suspended.suspended_until = timezone.now() + timedelta(hours=1)
        suspended.save(update_fields=["moderation_status", "suspended_until"])

        pending = self._user(
            "ticket-pending@example.com",
            organization=self.organization_1,
        )
        pending.email_verified = True
        pending.approval_status = User.ApprovalStatus.PENDING
        pending.is_active = False
        pending.save(
            update_fields=["email_verified", "approval_status", "is_active"]
        )

        unverified = self._user(
            "ticket-unverified@example.com",
            organization=self.organization_1,
        )
        unverified.email_verified = False
        unverified.save(update_fields=["email_verified"])

        banned = self._user(
            "ticket-banned@example.com",
            organization=self.organization_1,
        )
        banned.moderation_status = User.ModerationStatus.BANNED
        banned.save(update_fields=["moderation_status"])

        for user in (suspended, pending, unverified, banned):
            with self.subTest(user=user.email):
                access = str(RefreshToken.for_user(user).access_token)
                response = APIClient().get(
                    TICKETS_URL,
                    HTTP_AUTHORIZATION=f"Bearer {access}",
                )
                self.assertEqual(
                    response.status_code,
                    status.HTTP_401_UNAUTHORIZED,
                )

    def test_ticket_lists_and_details_obey_member_support_and_global_scopes(self):
        self._authenticate(self.member_1)
        member_list = self.client.get(TICKETS_URL)
        self.assertEqual(member_list.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["id"] for item in member_list.data["results"]},
            {self.ticket_1.pk},
        )
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{self.ticket_1_other.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{self.ticket_2.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        self._authenticate(self.support_1)
        support_list = self.client.get(TICKETS_URL)
        self.assertEqual(
            {item["id"] for item in support_list.data["results"]},
            {self.ticket_1.pk, self.ticket_1_other.pk},
        )
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{self.ticket_2.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(
                f"{TICKETS_URL}{self.ticket_1.pk}/"
            ).status_code,
            status.HTTP_200_OK,
        )

        self._authenticate(self.global_admin)
        global_list = self.client.get(TICKETS_URL)
        self.assertEqual(
            {item["id"] for item in global_list.data["results"]},
            {self.ticket_1.pk, self.ticket_1_other.pk, self.ticket_2.pk},
        )

    def test_support_specialization_scopes_every_ticket_endpoint_and_action(self):
        account_ticket = self._ticket(
            self.member_1,
            "Account-only ticket",
            ticket_type=self.account_type_1,
        )
        self._authenticate(self.support_1)
        event_count = account_ticket.events.count()

        inaccessible_requests = (
            self.client.get(TICKETS_URL),
            self.client.get(f"{TICKETS_URL}{account_ticket.pk}/"),
            self.client.get(f"{TICKETS_URL}{account_ticket.pk}/messages/"),
            self.client.post(
                f"{TICKETS_URL}{account_ticket.pk}/messages/",
                {"message": "Out-of-specialization reply"},
                format="json",
            ),
            self.client.post(
                f"{TICKETS_URL}{account_ticket.pk}/assign/",
                {"assigned_to": self.support_1.pk},
                format="json",
            ),
            self.client.post(f"{TICKETS_URL}{account_ticket.pk}/resolve/"),
            self.client.post(f"{TICKETS_URL}{account_ticket.pk}/close/"),
            self.client.post(f"{TICKETS_URL}{account_ticket.pk}/reopen/"),
        )
        self.assertEqual(
            [response.status_code for response in inaccessible_requests],
            [
                status.HTTP_200_OK,
                status.HTTP_404_NOT_FOUND,
                status.HTTP_404_NOT_FOUND,
                status.HTTP_404_NOT_FOUND,
                status.HTTP_404_NOT_FOUND,
                status.HTTP_404_NOT_FOUND,
                status.HTTP_404_NOT_FOUND,
                status.HTTP_404_NOT_FOUND,
            ],
        )
        self.assertNotIn(
            account_ticket.pk,
            {item["id"] for item in inaccessible_requests[0].data["results"]},
        )
        account_ticket.refresh_from_db()
        self.assertEqual(account_ticket.messages.count(), 0)
        self.assertEqual(account_ticket.events.count(), event_count)
        self.assertEqual(account_ticket.status, SupportTicket.Status.OPEN)
        self.assertIsNone(account_ticket.assigned_to_id)

        self._authenticate(self.support_1_other)
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{account_ticket.pk}/").status_code,
            status.HTTP_200_OK,
        )

    def test_ticket_type_catalog_is_scoped_by_role(self):
        inactive_type = TicketType.objects.create(
            organization=self.organization_1,
            name="Inactive",
            slug="inactive",
            is_active=False,
        )
        self._authenticate(self.member_1)
        response = self.client.get(TICKET_TYPES_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["id"] for item in response.data},
            set(
                TicketType.objects.filter(
                    organization=self.organization_1,
                    is_active=True,
                ).values_list("pk", flat=True)
            ),
        )
        self.assertNotIn(inactive_type.pk, {item["id"] for item in response.data})
        self.assertNotIn(self.general_type_2.pk, {item["id"] for item in response.data})

        SupportSpecialization.objects.create(
            support_user=self.support_1,
            ticket_type=inactive_type,
        )
        self._authenticate(self.support_1)
        response = self.client.get(TICKET_TYPES_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["id"] for item in response.data},
            {self.general_type_1.pk, inactive_type.pk},
        )
        self._authenticate(self.support_2)
        response = self.client.get(TICKET_TYPES_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({item["id"] for item in response.data}, {self.general_type_2.pk})

        self._authenticate(self.global_admin)
        response = self.client.get(TICKET_TYPES_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["id"] for item in response.data},
            set(TicketType.objects.values_list("pk", flat=True)),
        )
        self.assertEqual(
            APIClient().get(TICKET_TYPES_URL).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_ticket_creation_rejects_inactive_and_cross_organization_types(self):
        inactive_type = TicketType.objects.create(
            organization=self.organization_1,
            name="Inactive",
            slug="inactive",
            is_active=False,
        )
        self._authenticate(self.member_1)
        for ticket_type in (inactive_type, self.general_type_2):
            with self.subTest(ticket_type=ticket_type.pk):
                response = self.client.post(
                    TICKETS_URL,
                    {
                        "subject": "Type must be selectable",
                        "ticket_type": ticket_type.pk,
                        "description": "A valid description.",
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            SupportTicket.objects.filter(
                subject="Type must be selectable"
            ).exists()
        )

    def test_ticket_filters_are_applied_to_the_authorized_queryset(self):
        self.ticket_1.status = SupportTicket.Status.RESOLVED
        self.ticket_1.resolved_at = timezone.now()
        self.ticket_1.save(update_fields=["status", "resolved_at", "updated_at"])
        self._authenticate(self.member_1)

        matching = self.client.get(TICKETS_URL, {"status": "resolved"})
        invalid = self.client.get(TICKETS_URL, {"status": "not-a-status"})
        other_org_filter = self.client.get(
            TICKETS_URL,
            {"assigned_to": str(self.support_2.pk)},
        )
        type_filter = self.client.get(
            TICKETS_URL,
            {"ticket_type": str(self.general_type_1.pk)},
        )
        self.assertEqual(
            {item["id"] for item in matching.data["results"]},
            {self.ticket_1.pk},
        )
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(other_org_filter.data["count"], 0)
        self.assertEqual(
            {item["id"] for item in type_filter.data["results"]},
            {self.ticket_1.pk},
        )

    def test_member_replies_to_own_ticket_and_reply_updates_status(self):
        self._authenticate(self.member_1)
        response = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
            {"message": "I can provide additional details."},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        message = SupportTicketMessage.objects.get(pk=response.data["id"])
        self.assertEqual(message.sender, self.member_1)
        self.ticket_1.refresh_from_db()
        self.assertEqual(self.ticket_1.status, SupportTicket.Status.IN_PROGRESS)
        self.assertEqual(self.ticket_1.messages.count(), 1)

        conversation = self.client.get(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/"
        )
        self.assertEqual(conversation.status_code, status.HTTP_200_OK)
        self.assertEqual(len(conversation.data), 1)

    def test_member_cannot_reply_to_other_member_ticket_and_sender_cannot_be_spoofed(self):
        self._authenticate(self.member_1)
        cross_ticket = self.client.post(
            f"{TICKETS_URL}{self.ticket_1_other.pk}/messages/",
            {"message": "Not my ticket"},
            format="json",
        )
        spoofed_sender = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
            {"message": "Spoofed", "sender": self.member_1_other.pk},
            format="json",
        )
        self.assertEqual(cross_ticket.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(spoofed_sender.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(SupportTicketMessage.objects.exists())

    def test_support_replies_only_to_its_organization_and_sets_waiting_status(self):
        self._authenticate(self.support_1)
        response = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
            {"message": "We are looking into the issue."},
            format="json",
        )
        cross_org = self.client.post(
            f"{TICKETS_URL}{self.ticket_2.pk}/messages/",
            {"message": "Cross-organization attempt"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(cross_org.status_code, status.HTTP_404_NOT_FOUND)
        self.ticket_1.refresh_from_db()
        self.assertEqual(
            self.ticket_1.status,
            SupportTicket.Status.WAITING_FOR_USER,
        )
        self.assertEqual(
            SupportTicketMessage.objects.get().sender,
            self.support_1,
        )

    def test_global_admin_can_reply_across_organizations(self):
        self._authenticate(self.global_admin)
        response = self.client.post(
            f"{TICKETS_URL}{self.ticket_2.pk}/messages/",
            {"message": "Platform support response."},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            SupportTicketMessage.objects.get().sender,
            self.global_admin,
        )

    def test_resolved_ticket_member_reply_reopens_but_closed_ticket_reply_fails(self):
        self.ticket_1.status = SupportTicket.Status.RESOLVED
        self.ticket_1.resolved_at = timezone.now()
        self.ticket_1.save(update_fields=["status", "resolved_at", "updated_at"])
        self._authenticate(self.member_1)

        reopened = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
            {"message": "The issue still happens."},
            format="json",
        )
        self.assertEqual(reopened.status_code, status.HTTP_201_CREATED)
        self.ticket_1.refresh_from_db()
        self.assertEqual(self.ticket_1.status, SupportTicket.Status.IN_PROGRESS)
        self.assertIsNone(self.ticket_1.resolved_at)

        self.ticket_1.status = SupportTicket.Status.CLOSED
        self.ticket_1.closed_at = timezone.now()
        self.ticket_1.save(update_fields=["status", "closed_at", "updated_at"])
        blocked = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
            {"message": "Cannot reopen by reply."},
            format="json",
        )
        self.assertEqual(blocked.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.ticket_1.messages.count(), 1)

    def test_messages_cannot_be_modified_or_deleted_through_api(self):
        message = SupportTicketMessage.objects.create(
            ticket=self.ticket_1,
            sender=self.member_1,
            message="Immutable conversation entry.",
        )
        self._authenticate(self.member_1)
        url = f"{TICKETS_URL}{self.ticket_1.pk}/messages/"

        self.assertEqual(
            self.client.put(url, {"message": "Changed"}, format="json").status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.client.patch(url, {"message": "Changed"}, format="json").status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.client.delete(url).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertTrue(SupportTicketMessage.objects.filter(pk=message.pk).exists())

    def test_support_assignment_and_unassignment_are_validated(self):
        self._authenticate(self.support_1)
        url = f"{TICKETS_URL}{self.ticket_1.pk}/assign/"
        assigned = self.client.post(
            url,
            {"assigned_to": self.support_1_other.pk},
            format="json",
        )
        self.assertEqual(assigned.status_code, status.HTTP_200_OK)
        self.ticket_1.refresh_from_db()
        self.assertEqual(self.ticket_1.assigned_to, self.support_1_other)
        self.assertEqual(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.ASSIGNED
            ).count(),
            1,
        )

        unassigned = self.client.post(
            url,
            {"assigned_to": None},
            format="json",
        )
        self.assertEqual(unassigned.status_code, status.HTTP_200_OK)
        self.ticket_1.refresh_from_db()
        self.assertIsNone(self.ticket_1.assigned_to)
        self.assertEqual(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.UNASSIGNED
            ).count(),
            1,
        )

    def test_assignment_rejects_members_cross_org_and_ineligible_support(self):
        url = f"{TICKETS_URL}{self.ticket_1.pk}/assign/"
        self._authenticate(self.member_1)
        self.assertEqual(
            self.client.post(
                url,
                {"assigned_to": self.support_1.pk},
                format="json",
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self._authenticate(self.support_1)
        cross_org = self.client.post(
            url,
            {"assigned_to": self.support_2.pk},
            format="json",
        )
        self.assertEqual(cross_org.status_code, status.HTTP_400_BAD_REQUEST)
        unspecialized_support = self._user(
            "ticket-unspecialized-support@example.com",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        unspecialized = self.client.post(
            url,
            {"assigned_to": unspecialized_support.pk},
            format="json",
        )
        self.assertEqual(unspecialized.status_code, status.HTTP_400_BAD_REQUEST)

        User.objects.filter(pk=self.support_1_other.pk).update(
            moderation_status=User.ModerationStatus.SUSPENDED,
            suspended_until=timezone.now() + timedelta(hours=1),
            is_active=False,
        )
        ineligible = self.client.post(
            url,
            {"assigned_to": self.support_1_other.pk},
            format="json",
        )
        self.assertEqual(ineligible.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.ASSIGNED
            ).exists()
        )

    def test_global_admin_assigns_only_support_in_ticket_organization(self):
        self._authenticate(self.global_admin)
        valid = self.client.post(
            f"{TICKETS_URL}{self.ticket_2.pk}/assign/",
            {"assigned_to": self.support_2.pk},
            format="json",
        )
        invalid = self.client.post(
            f"{TICKETS_URL}{self.ticket_2.pk}/assign/",
            {"assigned_to": self.support_1.pk},
            format="json",
        )
        self.assertEqual(valid.status_code, status.HTTP_200_OK)
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)

    def test_support_resolves_and_member_closes_resolved_ticket(self):
        self._authenticate(self.member_1)
        denied = self.client.post(f"{TICKETS_URL}{self.ticket_1.pk}/resolve/")
        self.assertEqual(denied.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.ticket_1.events.exists())

        self._authenticate(self.support_1)
        resolved = self.client.post(f"{TICKETS_URL}{self.ticket_1.pk}/resolve/")
        self.assertEqual(resolved.status_code, status.HTTP_200_OK)
        self.ticket_1.refresh_from_db()
        resolved_at = self.ticket_1.resolved_at
        self.assertEqual(self.ticket_1.status, SupportTicket.Status.RESOLVED)
        self.assertIsNotNone(resolved_at)
        self.assertIsNone(self.ticket_1.closed_at)
        self.assertEqual(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.RESOLVED
            ).count(),
            1,
        )

        self._authenticate(self.member_1)
        closed = self.client.post(f"{TICKETS_URL}{self.ticket_1.pk}/close/")
        self.assertEqual(closed.status_code, status.HTTP_200_OK)
        self.ticket_1.refresh_from_db()
        self.assertEqual(self.ticket_1.status, SupportTicket.Status.CLOSED)
        self.assertEqual(self.ticket_1.resolved_at, resolved_at)
        self.assertIsNotNone(self.ticket_1.closed_at)

    def test_support_can_close_and_reopen_ticket_and_invalid_actions_add_no_events(self):
        self._authenticate(self.support_1)
        invalid_reopen = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/reopen/"
        )
        self.assertEqual(invalid_reopen.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.REOPENED
            ).exists()
        )

        closed = self.client.post(f"{TICKETS_URL}{self.ticket_1.pk}/close/")
        self.assertEqual(closed.status_code, status.HTTP_200_OK)
        self.ticket_1.refresh_from_db()
        self.assertEqual(self.ticket_1.status, SupportTicket.Status.CLOSED)
        self.assertIsNotNone(self.ticket_1.closed_at)

        reopened = self.client.post(f"{TICKETS_URL}{self.ticket_1.pk}/reopen/")
        self.assertEqual(reopened.status_code, status.HTTP_200_OK)
        self.ticket_1.refresh_from_db()
        self.assertEqual(self.ticket_1.status, SupportTicket.Status.IN_PROGRESS)
        self.assertIsNone(self.ticket_1.closed_at)
        self.assertIsNone(self.ticket_1.resolved_at)
        self.assertEqual(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.REOPENED
            ).count(),
            1,
        )

    def test_member_cannot_close_unresolved_ticket(self):
        self._authenticate(self.member_1)
        response = self.client.post(f"{TICKETS_URL}{self.ticket_1.pk}/close/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            self.ticket_1.events.filter(
                event_type=SupportTicketEvent.EventType.CLOSED
            ).exists()
        )

    def test_global_admin_can_manage_tickets_across_organizations(self):
        self._authenticate(self.global_admin)
        resolved = self.client.post(f"{TICKETS_URL}{self.ticket_2.pk}/resolve/")
        self.assertEqual(resolved.status_code, status.HTTP_200_OK)
        self.ticket_2.refresh_from_db()
        self.assertEqual(self.ticket_2.status, SupportTicket.Status.RESOLVED)

    def test_events_are_visible_only_through_ticket_scope_and_read_only(self):
        event = SupportTicketEvent.objects.create(
            ticket=self.ticket_1,
            actor=self.support_1,
            event_type=SupportTicketEvent.EventType.RESOLVED,
            description="Ticket was resolved.",
        )
        self._authenticate(self.member_1)
        detail = self.client.get(f"{TICKETS_URL}{self.ticket_1.pk}/")
        other_member = self.client.get(f"{TICKETS_URL}{self.ticket_1_other.pk}/")
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(detail.data["events"][0]["id"], event.pk)
        self.assertNotIn("actor", detail.data["events"][0])
        self.assertEqual(other_member.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self.client.patch(
                f"{TICKETS_URL}{self.ticket_1.pk}/",
                {"status": "closed"},
                format="json",
            ).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def test_support_reply_and_resolution_notify_only_active_ticket_creator(self):
        self._authenticate(self.support_1)
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                reply = self.client.post(
                    f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
                    {"message": "Support response."},
                    format="json",
                )
        self.assertEqual(reply.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.member_1.email])
        support_reply_notification = Notification.objects.get(
            recipient=self.member_1,
            event_type="support_reply",
        )
        self.assertEqual(
            support_reply_notification.action,
            {
                "type": "navigate",
                "target_type": "ticket",
                "target_id": self.ticket_1.pk,
            },
        )

        mail.outbox.clear()
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                resolved = self.client.post(
                    f"{TICKETS_URL}{self.ticket_1.pk}/resolve/"
                )
        self.assertEqual(resolved.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.member_1.email])
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                repeated = self.client.post(
                    f"{TICKETS_URL}{self.ticket_1.pk}/resolve/"
                )
        self.assertEqual(repeated.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(callbacks, [])
        self.assertEqual(len(mail.outbox), 1)

    def test_member_reply_notifies_assigned_support_and_email_failure_does_not_rollback(self):
        self.ticket_1.assigned_to = self.support_1_other
        self.ticket_1.save(update_fields=["assigned_to", "updated_at"])
        self._authenticate(self.member_1)

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
                    {"message": "Member follow-up."},
                    format="json",
                )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(mail.outbox[0].to, [self.support_1_other.email])
        notification = Notification.objects.get(
            recipient=self.support_1_other,
            event_type="ticket_member_reply",
        )
        self.assertEqual(
            notification.action,
            {
                "type": "navigate",
                "target_type": "ticket",
                "target_id": self.ticket_1.pk,
            },
        )
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.support_1,
                event_type="ticket_member_reply",
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.support_2,
                event_type="ticket_member_reply",
            ).exists()
        )
        create_notification(
            recipient=self.support_1_other,
            title="پاسخ جدید از عضو",
            message=f'عضو به درخواست "{self.ticket_1.subject}" پاسخ داد.',
            event_type="ticket_member_reply",
            action={
                "type": "navigate",
                "target_type": "ticket",
                "target_id": self.ticket_1.pk,
            },
            dedupe_key=f"ticket-member-reply:{response.data['id']}",
        )
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.support_1_other,
                event_type="ticket_member_reply",
            ).count(),
            1,
        )

        self.ticket_1.refresh_from_db()
        self.ticket_1.status = SupportTicket.Status.OPEN
        self.ticket_1.save(update_fields=["status", "updated_at"])
        mail.outbox.clear()
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with patch(
                "apps.support.email_utils.EmailMultiAlternatives.send",
                side_effect=SMTPException("smtp unavailable"),
            ):
                with self.assertLogs("apps.support.email_utils", level="ERROR"):
                    with self.captureOnCommitCallbacks(execute=True):
                        failed_email_response = self.client.post(
                            TICKETS_URL,
                            {
                                "subject": "Persist despite mail error",
                                "ticket_type": self.general_type_1.pk,
                                "description": "Ticket creation must commit.",
                            },
                            format="json",
                        )
        self.assertEqual(
            failed_email_response.status_code,
            status.HTTP_201_CREATED,
        )
        self.assertTrue(
            SupportTicket.objects.filter(
                subject="Persist despite mail error",
                created_by=self.member_1,
            ).exists()
        )

    def test_member_reply_without_assignment_does_not_create_in_app_notification(self):
        self._authenticate(self.member_1)
        response = self.client.post(
            f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
            {"message": "Unassigned ticket follow-up."},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(
            Notification.objects.filter(
                event_type="ticket_member_reply",
                action__target_id=self.ticket_1.pk,
            ).exists()
        )

    def test_member_reply_skips_ineligible_assignee_but_keeps_email_fallback(self):
        self.ticket_1.assigned_to = self.support_1_other
        self.ticket_1.save(update_fields=["assigned_to", "updated_at"])
        User.objects.filter(pk=self.support_1_other.pk).update(
            moderation_status=User.ModerationStatus.SUSPENDED,
            suspended_until=timezone.now() + timedelta(hours=1),
            is_active=False,
        )
        self._authenticate(self.member_1)

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
                    {"message": "Follow-up for the ticket."},
                    format="json",
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(mail.outbox[0].to, [self.support_1.email])
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.support_1_other,
                event_type="ticket_member_reply",
            ).exists()
        )
        self.assertFalse(
            Notification.objects.filter(event_type="ticket_member_reply").exists()
        )

    def test_member_reply_notification_failure_does_not_rollback_reply(self):
        self.ticket_1.assigned_to = self.support_1
        self.ticket_1.save(update_fields=["assigned_to", "updated_at"])
        self._authenticate(self.member_1)

        with patch(
            "apps.notifications.models.Notification.objects.get_or_create",
            side_effect=DatabaseError("notification storage unavailable"),
        ):
            with self.assertLogs("apps.notifications.services", level="ERROR"):
                response = self.client.post(
                    f"{TICKETS_URL}{self.ticket_1.pk}/messages/",
                    {"message": "Persist despite notification error."},
                    format="json",
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            SupportTicketMessage.objects.filter(
                ticket=self.ticket_1,
                message="Persist despite notification error.",
            ).exists()
        )

    def test_ticket_email_recipients_are_limited_to_matching_specializations(self):
        self._authenticate(self.member_1)
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    TICKETS_URL,
                    {
                        "subject": "Account-specific notification",
                        "ticket_type": self.account_type_1.pk,
                        "description": "Only account specialists should receive this.",
                    },
                    format="json",
                )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.support_1_other.email])
        self.assertNotIn(self.support_1.email, mail.outbox[0].to)
        self.assertNotIn(self.support_2.email, mail.outbox[0].to)

    def test_ticket_creation_notifies_only_eligible_specialists_and_deduplicates(self):
        support_users = []
        account_states = (
            ("inactive", {"is_active": False}),
            ("unverified", {"email_verified": False, "is_active": False}),
            ("unapproved", {
                "approval_status": User.ApprovalStatus.PENDING,
                "is_active": False,
            }),
            ("suspended", {
                "moderation_status": User.ModerationStatus.SUSPENDED,
                "suspended_until": timezone.now() + timedelta(hours=1),
                "is_active": False,
            }),
        )
        for label, fields in account_states:
            support_user = self._user(
                f"ticket-created-{label}@example.com",
                role=User.Role.ORGANIZATION_SUPPORT,
                organization=self.organization_1,
            )
            User.objects.filter(pk=support_user.pk).update(**fields)
            SupportSpecialization.objects.create(
                support_user=support_user,
                ticket_type=self.general_type_1,
            )
            support_users.append(support_user)

        unspecialized = self._user(
            "ticket-created-unspecialized@example.com",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        self._authenticate(self.member_1)

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    TICKETS_URL,
                    {
                        "subject": "Specialist routing",
                        "ticket_type": self.general_type_1.pk,
                        "description": "Notify only eligible specialists.",
                    },
                    format="json",
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        ticket = SupportTicket.objects.get(pk=response.data["id"])
        self.assertIsNone(ticket.assigned_to_id)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            set(mail.outbox[0].to),
            {self.support_1.email, self.support_1_other.email},
        )
        notifications = Notification.objects.filter(
            event_type="ticket_created",
            action__target_id=ticket.pk,
        )
        self.assertEqual(
            set(notifications.values_list("recipient_id", flat=True)),
            {self.support_1.pk, self.support_1_other.pk},
        )
        self.assertEqual(
            notifications.values_list("dedupe_key", flat=True).distinct().count(),
            2,
        )
        self.assertFalse(
            notifications.filter(recipient=self.member_1).exists()
        )
        self.assertFalse(
            notifications.filter(recipient=self.support_2).exists()
        )
        self.assertFalse(notifications.filter(recipient=unspecialized).exists())
        self.assertFalse(
            notifications.filter(
                recipient_id__in=[user.pk for user in support_users]
            ).exists()
        )

        for recipient in (self.support_1, self.support_1_other):
            create_notification(
                recipient=recipient,
                title="Duplicate attempt",
                message="This should not create another record.",
                event_type="ticket_created",
                action={
                    "type": "navigate",
                    "target_type": "ticket",
                    "target_id": ticket.pk,
                },
                dedupe_key=f"ticket-created:{ticket.pk}:{recipient.pk}",
            )
        self.assertEqual(notifications.count(), 2)

    def test_ticket_creation_notification_failure_does_not_rollback_ticket(self):
        self._authenticate(self.member_1)
        with patch(
            "apps.notifications.models.Notification.objects.get_or_create",
            side_effect=DatabaseError("notification storage unavailable"),
        ):
            with self.assertLogs("apps.notifications.services", level="ERROR"):
                response = self.client.post(
                    TICKETS_URL,
                    {
                        "subject": "Persist despite notification error",
                        "ticket_type": self.general_type_1.pk,
                        "description": "Ticket creation must commit.",
                    },
                    format="json",
                )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            SupportTicket.objects.filter(pk=response.data["id"]).exists()
        )


@skipUnless(
    connection.vendor == "postgresql",
    "PostgreSQL locking regression tests require PostgreSQL.",
)
class PostgreSQLSupportTicketLockingTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            name="PostgreSQL Support Org",
            slug="postgres-support-org",
        )
        self.other_organization = Organization.objects.create(
            name="PostgreSQL Other Org",
            slug="postgres-other-org",
        )
        self.ticket_type = TicketType.objects.create(
            organization=self.organization,
            name="General",
            slug="general",
        )
        self.other_ticket_type = TicketType.objects.create(
            organization=self.organization,
            name="Account",
            slug="account",
        )
        self.other_org_ticket_type = TicketType.objects.create(
            organization=self.other_organization,
            name="General",
            slug="general",
        )
        self.member = User.objects.create_user(
            email="postgres-ticket-member@example.com",
            password=VALID_PASSWORD,
            organization=self.organization,
            role=User.Role.MEMBER,
        )
        self.other_member = User.objects.create_user(
            email="postgres-other-member@example.com",
            password=VALID_PASSWORD,
            organization=self.organization,
            role=User.Role.MEMBER,
        )
        self.support = User.objects.create_user(
            email="postgres-ticket-support@example.com",
            password=VALID_PASSWORD,
            organization=self.organization,
            role=User.Role.ORGANIZATION_SUPPORT,
        )
        self.other_support = User.objects.create_user(
            email="postgres-other-support@example.com",
            password=VALID_PASSWORD,
            organization=self.other_organization,
            role=User.Role.ORGANIZATION_SUPPORT,
        )
        self.global_admin = User.objects.create_superuser(
            email="postgres-ticket-admin@example.com",
            password=VALID_PASSWORD,
        )
        SupportSpecialization.objects.create(
            support_user=self.support,
            ticket_type=self.ticket_type,
        )
        SupportSpecialization.objects.create(
            support_user=self.other_support,
            ticket_type=self.other_org_ticket_type,
        )
        self.client = APIClient()

    def _ticket(self, creator, ticket_type, subject, **fields):
        return SupportTicket.objects.create(
            organization=ticket_type.organization,
            ticket_type=ticket_type,
            created_by=creator,
            subject=subject,
            description="PostgreSQL row-lock regression ticket.",
            **fields,
        )

    def _post_as_support(self, path, data=None):
        self.client.force_authenticate(user=self.support)
        return self.client.post(path, data or {}, format="json")

    def test_support_message_creation_uses_postgresql_compatible_lock(self):
        ticket = self._ticket(self.member, self.ticket_type, "Support message")
        response = self._post_as_support(
            f"{TICKETS_URL}{ticket.pk}/messages/",
            {"message": "Support response."},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_support_assignment_uses_postgresql_compatible_lock(self):
        ticket = self._ticket(self.member, self.ticket_type, "Support assignment")
        response = self._post_as_support(
            f"{TICKETS_URL}{ticket.pk}/assign/",
            {"assigned_to": self.support.pk},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_support_resolution_uses_postgresql_compatible_lock(self):
        ticket = self._ticket(self.member, self.ticket_type, "Support resolution")
        response = self._post_as_support(
            f"{TICKETS_URL}{ticket.pk}/resolve/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_support_closure_uses_postgresql_compatible_lock(self):
        ticket = self._ticket(self.member, self.ticket_type, "Support closure")
        response = self._post_as_support(f"{TICKETS_URL}{ticket.pk}/close/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_support_reopening_uses_postgresql_compatible_lock(self):
        ticket = self._ticket(
            self.member,
            self.ticket_type,
            "Support reopening",
            status=SupportTicket.Status.CLOSED,
            closed_at=timezone.now(),
        )
        response = self._post_as_support(f"{TICKETS_URL}{ticket.pk}/reopen/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_postgresql_ticket_scopes_and_global_admin_access_are_preserved(self):
        own_ticket = self._ticket(
            self.member,
            self.ticket_type,
            "Member-owned",
        )
        other_member_ticket = self._ticket(
            self.other_member,
            self.ticket_type,
            "Other member",
        )
        other_type_ticket = self._ticket(
            self.member,
            self.other_ticket_type,
            "Other specialization",
        )
        other_org_ticket = self._ticket(
            self.other_member,
            self.other_org_ticket_type,
            "Other organization",
        )

        self.client.force_authenticate(user=self.member)
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{other_member_ticket.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )

        self.client.force_authenticate(user=self.support)
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{other_org_ticket.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{other_type_ticket.pk}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{own_ticket.pk}/").status_code,
            status.HTTP_200_OK,
        )

        self.client.force_authenticate(user=self.global_admin)
        self.assertEqual(
            self.client.get(f"{TICKETS_URL}{other_org_ticket.pk}/").status_code,
            status.HTTP_200_OK,
        )


class TicketTypeMigrationTests(TransactionTestCase):
    migrate_from = [("support", "0001_initial")]
    migrate_to = [("support", "0002_ticket_types_and_specializations")]

    def setUp(self):
        super().setUp()
        MigrationExecutor(connection).migrate(self.migrate_from)
        old_apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_from
        ).apps
        Organization = old_apps.get_model("users", "Organization")
        User = old_apps.get_model("users", "User")
        SupportTicket = old_apps.get_model("support", "SupportTicket")
        SupportTicketMessage = old_apps.get_model(
            "support",
            "SupportTicketMessage",
        )
        SupportTicketEvent = old_apps.get_model("support", "SupportTicketEvent")

        organization, _ = Organization.objects.get_or_create(
            slug="organization-1",
            defaults={"name": "Organization 1", "is_active": True},
        )
        self.member = User.objects.create(
            email="migration-member@example.com",
            password="!",
            first_name="Migration",
            last_name="Member",
            is_staff=False,
            is_superuser=False,
            is_active=True,
            role="member",
            email_verified=True,
            approval_status="approved",
            moderation_status="active",
            organization_id=organization.pk,
        )
        ticket = SupportTicket.objects.create(
            organization_id=organization.pk,
            created_by_id=self.member.pk,
            subject="Preserve this legacy ticket",
            category="technical",
            description="Existing ticket data must remain attached.",
        )
        SupportTicketMessage.objects.create(
            ticket_id=ticket.pk,
            sender_id=self.member.pk,
            message="Existing conversation entry.",
        )
        SupportTicketEvent.objects.create(
            ticket_id=ticket.pk,
            actor_id=self.member.pk,
            event_type="created",
            description="Existing ticket event.",
        )
        self.ticket_id = ticket.pk
        MigrationExecutor(connection).migrate(self.migrate_to)

    def tearDown(self):
        MigrationExecutor(connection).migrate(self.migrate_to)
        super().tearDown()

    def test_existing_ticket_relationships_survive_forward_and_reverse_migration(self):
        current_apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_to
        ).apps
        SupportTicket = current_apps.get_model("support", "SupportTicket")
        ticket = SupportTicket.objects.get(pk=self.ticket_id)
        self.assertEqual(ticket.ticket_type.slug, "technical")
        self.assertEqual(ticket.ticket_type.organization_id, ticket.organization_id)
        self.assertEqual(ticket.messages.count(), 1)
        self.assertEqual(ticket.events.count(), 1)
        self.assertEqual(ticket.messages.get().message, "Existing conversation entry.")

        MigrationExecutor(connection).migrate(self.migrate_from)
        old_apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_from
        ).apps
        LegacyTicket = old_apps.get_model("support", "SupportTicket")
        ticket = LegacyTicket.objects.get(pk=self.ticket_id)
        self.assertEqual(ticket.category, "technical")
        self.assertEqual(ticket.messages.count(), 1)
        self.assertEqual(ticket.events.count(), 1)
