from datetime import timedelta
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.core import mail
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.notifications.models import Notification
from apps.opportunities.models import Opportunity
from apps.users.models import Organization, PortfolioItem, User

from .models import Invitation


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    FRONTEND_URL="https://teamup.example.test",
    FRONTEND_OPPORTUNITY_DETAIL_PATH="/opportunities/{id}",
)
class InvitationAPITests(TestCase):
    def setUp(self):
        mail.outbox.clear()
        self.client = APIClient()
        self.organization = Organization.objects.create(
            name="Invitation Org",
            slug="invitation-org",
        )
        self.other_organization = Organization.objects.create(
            name="Other Invitation Org",
            slug="other-invitation-org",
        )
        self.owner = self.make_member("owner@example.com", self.organization)
        self.invitee = self.make_member("invitee@example.com", self.organization)
        self.other = self.make_member("other@example.com", self.organization)
        self.other_owner = self.make_member(
            "other-owner@example.com",
            self.organization,
        )
        self.external_member = self.make_member(
            "external@example.com",
            self.other_organization,
        )
        self.opportunity = self.make_opportunity(self.owner)

    @staticmethod
    def make_member(email, organization, **fields):
        return User.objects.create_user(
            email=email,
            password="secure-test-password",
            organization=organization,
            **fields,
        )

    @staticmethod
    def make_opportunity(owner, **changes):
        fields = {
            "owner": owner,
            "title": "Collaborative project",
            "category": PortfolioItem.ItemType.PROJECT,
            "weekly_time_commitment_hours": Decimal("4.00"),
            "status": Opportunity.Status.PUBLISHED,
        }
        fields.update(changes)
        return Opportunity.objects.create(**fields)

    def make_invitation(self, opportunity=None, invitee=None, **changes):
        fields = {
            "opportunity": opportunity or self.opportunity,
            "inviter": (opportunity or self.opportunity).owner,
            "invitee": invitee or self.invitee,
        }
        fields.update(changes)
        return Invitation.objects.create(**fields)

    def send_invitation(self, owner=None, opportunity=None, invitee=None):
        self.client.force_authenticate(owner or self.owner)
        return self.client.post(
            "/api/invitations/",
            {
                "opportunity_id": (opportunity or self.opportunity).pk,
                "invitee_id": (invitee or self.invitee).pk,
            },
            format="json",
        )

    def test_owner_can_send_and_notification_and_email_are_created(self):
        self.client.force_authenticate(self.owner)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/invitations/",
                {
                    "opportunity_id": self.opportunity.pk,
                    "invitee_id": self.invitee.pk,
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invitation = Invitation.objects.get(pk=response.data["id"])
        self.assertEqual(invitation.opportunity, self.opportunity)
        self.assertEqual(invitation.inviter, self.owner)
        self.assertEqual(invitation.invitee, self.invitee)
        self.assertEqual(invitation.status, Invitation.Status.PENDING)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.invitee,
                event_type="invitation_received",
            ).exists()
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"/opportunities/{self.opportunity.pk}", mail.outbox[0].body)
        self.assertNotIn(self.invitee.email, response.content.decode())

    def test_non_owner_cannot_send_invitation(self):
        response = self.send_invitation(owner=self.other)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Invitation.objects.exists())

    def test_application_and_pending_invitation_return_structured_conflicts(self):
        invitation = self.make_invitation()
        response = self.send_invitation()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "user_already_invited")
        self.assertEqual(response.data["invitation_id"], invitation.pk)
        for application_status in Application.Status.values:
            with self.subTest(status=application_status):
                application = Application.objects.create(opportunity=self.opportunity, applicant=self.invitee, status=application_status)
                response = self.send_invitation()
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.data["code"], "user_already_applied")
                self.assertEqual(response.data["application_status"], application_status)
                application.delete()
        invitation.status = Invitation.Status.ACCEPTED
        invitation.save()
        response = self.send_invitation()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["invitation_status"], "accepted")

    def test_cross_organization_opportunities_and_invitees_are_hidden(self):
        external_opportunity = self.make_opportunity(self.external_member)

        response = self.send_invitation(opportunity=external_opportunity)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        response = self.send_invitation(invitee=self.external_member)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(Invitation.objects.exists())

    def test_ineligible_invitee_is_rejected(self):
        ineligible_members = (
            self.make_member(
                "unverified@example.com",
                self.organization,
                email_verified=False,
                is_active=False,
            ),
            self.make_member(
                "unapproved@example.com",
                self.organization,
                approval_status=User.ApprovalStatus.PENDING,
                is_active=False,
            ),
            self.make_member(
                "banned@example.com",
                self.organization,
                moderation_status=User.ModerationStatus.BANNED,
                is_active=False,
            ),
        )

        for invitee in ineligible_members:
            with self.subTest(invitee=invitee.email):
                response = self.send_invitation(invitee=invitee)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.assertFalse(Invitation.objects.exists())

    def test_invitee_without_a_required_profile_is_not_found(self):
        profileless = self.make_member("profileless@example.com", self.organization)
        profileless.profile.delete()

        response = self.send_invitation(invitee=profileless)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(Invitation.objects.exists())

    def test_ineligible_opportunity_owner_cannot_send(self):
        self.owner.email_verified = False
        self.owner.save(update_fields=["email_verified"])

        response = self.send_invitation()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Invitation.objects.exists())

    def test_duplicate_pending_invitation_conflicts_but_declined_can_be_resent(self):
        first = self.send_invitation()
        duplicate = self.send_invitation()

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(duplicate.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(Invitation.objects.count(), 1)

        Invitation.objects.filter(pk=first.data["id"]).update(
            status=Invitation.Status.DECLINED
        )
        resent = self.send_invitation()
        self.assertEqual(resent.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resent.data["previous_invitation_status"], "declined")
        self.assertEqual(Invitation.objects.count(), 2)

    def test_ineligible_opportunities_cannot_be_invited_to(self):
        draft = self.make_opportunity(
            self.owner,
            title="Draft opportunity",
            status=Opportunity.Status.DRAFT,
        )
        suspended = self.make_opportunity(
            self.owner,
            title="Suspended opportunity",
            moderation_status=Opportunity.ModerationStatus.SUSPENDED,
        )
        self.client.force_authenticate(self.owner)

        for opportunity in (draft, suspended):
            with self.subTest(opportunity=opportunity.title):
                response = self.client.post(
                    "/api/invitations/",
                    {
                        "opportunity_id": opportunity.pk,
                        "invitee_id": self.invitee.pk,
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.assertFalse(Invitation.objects.exists())

    def test_inviter_cannot_invite_themselves(self):
        response = self.send_invitation(invitee=self.owner)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Invitation.objects.exists())

    def test_invitee_can_accept_and_decline_pending_invitations(self):
        second_opportunity = self.make_opportunity(
            self.owner,
            title="Second opportunity",
        )
        accepted = self.make_invitation()
        declined = self.make_invitation(opportunity=second_opportunity)
        old_updated_at = timezone.now() - timedelta(days=1)
        Invitation.objects.filter(pk=accepted.pk).update(updated_at=old_updated_at)
        Invitation.objects.filter(pk=declined.pk).update(updated_at=old_updated_at)
        self.client.force_authenticate(self.invitee)

        accept_response = self.client.post(
            f"/api/invitations/{accepted.pk}/accept/"
        )
        decline_response = self.client.post(
            f"/api/invitations/{declined.pk}/decline/"
        )

        self.assertEqual(accept_response.status_code, status.HTTP_200_OK)
        self.assertEqual(decline_response.status_code, status.HTTP_200_OK)
        accepted.refresh_from_db()
        declined.refresh_from_db()
        self.assertEqual(accepted.status, Invitation.Status.ACCEPTED)
        self.assertEqual(declined.status, Invitation.Status.DECLINED)
        self.assertGreater(accepted.updated_at, old_updated_at)
        self.assertGreater(declined.updated_at, old_updated_at)
        application = Application.objects.get(opportunity=self.opportunity, applicant=self.invitee)
        self.assertEqual(application.status, Application.Status.PENDING)
        self.assertEqual(accept_response.data["invitation"]["status"], "accepted")
        self.assertEqual(accept_response.data["application"], {"id": application.pk, "status": "pending"})
        self.assertFalse(Application.objects.filter(opportunity=second_opportunity, applicant=self.invitee).exists())
        notification = Notification.objects.get(recipient=self.owner, event_type="invitation_accepted")
        self.assertEqual(notification.action["target_id"], self.opportunity.pk)
        self.assertEqual(notification.action["section"], "applications")
        self.assertIn("درخواست", notification.message)

    def test_created_application_appears_in_lists_and_owner_can_review(self):
        for action in ("accept", "reject"):
            with self.subTest(action=action):
                opportunity = self.make_opportunity(self.owner, title=f"Review {action}")
                invitation = self.make_invitation(opportunity=opportunity)
                self.client.force_authenticate(self.invitee)
                result = self.client.post(f"/api/invitations/{invitation.pk}/accept/")
                application_id = result.data["application"]["id"]
                self.assertEqual(result.data["application"]["status"], "pending")
                mine = self.client.get("/api/applications/mine/")
                self.assertIn(application_id, [item["id"] for item in mine.data["results"]])
                self.client.force_authenticate(self.owner)
                owner_list = self.client.get(f"/api/opportunities/{opportunity.pk}/applications/")
                application = next(item for item in owner_list.data["results"] if item["id"] == application_id)
                self.assertEqual(application["applicant"]["id"], self.invitee.pk)
                self.assertEqual(self.client.get(f"/api/users/{self.invitee.pk}/").status_code, 200)
                reviewed = self.client.post(f"/api/applications/{application_id}/{action}/")
                self.assertEqual(reviewed.status_code, 200)
                self.assertEqual(reviewed.data["status"], "accepted" if action == "accept" else "rejected")

    def test_existing_application_preserves_status_and_invitation(self):
        for application_status in (Application.Status.PENDING, Application.Status.ACCEPTED, Application.Status.REJECTED, Application.Status.WITHDRAWN):
            with self.subTest(application_status=application_status):
                opportunity = self.make_opportunity(self.owner, title=f"Existing {application_status}")
                invitation = self.make_invitation(opportunity=opportunity)
                application = Application.objects.create(opportunity=opportunity, applicant=self.invitee, status=application_status)
                self.client.force_authenticate(self.invitee)
                response = self.client.post(f"/api/invitations/{invitation.pk}/accept/")
                self.assertEqual(response.status_code, 400)
                application.refresh_from_db()
                invitation.refresh_from_db()
                self.assertEqual(application.status, application_status)
                self.assertEqual(invitation.status, Invitation.Status.PENDING)
                self.assertEqual(Application.objects.filter(opportunity=opportunity, applicant=self.invitee).count(), 1)

    def test_repeat_accept_does_not_duplicate_application_or_notification(self):
        invitation = self.make_invitation()
        self.client.force_authenticate(self.invitee)
        self.assertEqual(self.client.post(f"/api/invitations/{invitation.pk}/accept/").status_code, 200)
        self.assertEqual(self.client.post(f"/api/invitations/{invitation.pk}/accept/").status_code, 400)
        self.assertEqual(Application.objects.filter(opportunity=self.opportunity, applicant=self.invitee).count(), 1)
        self.assertEqual(Notification.objects.filter(event_type="invitation_accepted", recipient=self.owner).count(), 1)

    def test_failed_application_creation_rolls_back_invitation(self):
        invitation = self.make_invitation()
        self.client.force_authenticate(self.invitee)
        with patch("apps.invitations.views.Application.objects.create", side_effect=RuntimeError("creation failure")):
            self.assertEqual(self.client.post(f"/api/invitations/{invitation.pk}/accept/").status_code, 500)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.PENDING)
        self.assertFalse(Application.objects.filter(opportunity=self.opportunity, applicant=self.invitee).exists())
        self.assertFalse(Notification.objects.filter(event_type="invitation_accepted").exists())

    def test_unpublished_or_suspended_opportunity_cannot_create_application(self):
        invitation = self.make_invitation()
        self.client.force_authenticate(self.invitee)
        for field, value in (("status", Opportunity.Status.CLOSED), ("moderation_status", Opportunity.ModerationStatus.SUSPENDED)):
            with self.subTest(field=field):
                Opportunity.objects.filter(pk=self.opportunity.pk).update(**{field: value})
                self.assertEqual(self.client.post(f"/api/invitations/{invitation.pk}/accept/").status_code, 400)
                Opportunity.objects.filter(pk=self.opportunity.pk).update(status=Opportunity.Status.PUBLISHED, moderation_status=Opportunity.ModerationStatus.NORMAL)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.PENDING)

    def test_non_recipient_cannot_respond(self):
        invitation = self.make_invitation()
        self.client.force_authenticate(self.other)

        response = self.client.post(
            f"/api/invitations/{invitation.pk}/accept/"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.PENDING)

    def test_processed_invitation_cannot_be_changed_again(self):
        invitation = self.make_invitation(status=Invitation.Status.ACCEPTED)
        self.client.force_authenticate(self.invitee)

        response = self.client.post(
            f"/api/invitations/{invitation.pk}/decline/"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, Invitation.Status.ACCEPTED)

    def test_received_and_sent_lists_are_scoped_to_the_requester(self):
        own_received = self.make_invitation()
        own_sent_to_other = self.make_invitation(invitee=self.other)
        other_opportunity = self.make_opportunity(
            self.other_owner,
            title="Another owner's opportunity",
        )
        other_sent = self.make_invitation(
            opportunity=other_opportunity,
            invitee=self.other,
        )

        self.client.force_authenticate(self.invitee)
        received_response = self.client.get("/api/invitations/received/")
        self.assertEqual(received_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["id"] for item in received_response.data["results"]],
            [own_received.pk],
        )

        self.client.force_authenticate(self.owner)
        sent_response = self.client.get("/api/invitations/sent/")
        self.assertEqual(sent_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            {item["id"] for item in sent_response.data["results"]},
            {own_received.pk, own_sent_to_other.pk},
        )
        self.assertNotIn(other_sent.pk, {item["id"] for item in sent_response.data["results"]})

        self.client.force_authenticate(self.other)
        own_received_response = self.client.get("/api/invitations/received/")
        self.assertEqual(own_received_response.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.other_owner)
        other_sent_response = self.client.get("/api/invitations/sent/")
        self.assertEqual(
            {item["id"] for item in own_received_response.data["results"]},
            {own_sent_to_other.pk, other_sent.pk},
        )
        self.assertEqual(
            [item["id"] for item in other_sent_response.data["results"]],
            [other_sent.pk],
        )

    def test_organization_support_cannot_send_or_list_sent_invitations(self):
        support = User.objects.create_user(
            email="support@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization,
        )
        self.client.force_authenticate(support)

        send_response = self.client.post(
            "/api/invitations/",
            {
                "opportunity_id": self.opportunity.pk,
                "invitee_id": self.invitee.pk,
            },
            format="json",
        )
        sent_response = self.client.get("/api/invitations/sent/")

        self.assertEqual(send_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(sent_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Invitation.objects.exists())


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class InvitationAcceptanceConcurrencyTests(TransactionTestCase):
    def test_concurrent_sends_create_one_pending_invitation(self):
        organization = Organization.objects.create(name="Send concurrency", slug="send-concurrency")
        owner = User.objects.create_user(email="send-owner@example.com", organization=organization)
        invitee = User.objects.create_user(email="send-invitee@example.com", organization=organization)
        opportunity = Opportunity.objects.create(owner=owner, organization=organization, title="Concurrency", category="project", weekly_time_commitment_hours=1, status=Opportunity.Status.PUBLISHED)
        barrier = Barrier(2)

        def send():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=owner.pk))
                barrier.wait(timeout=15)
                return client.post("/api/invitations/", {"opportunity_id": opportunity.pk, "invitee_id": invitee.pk}, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(send) for _ in range(2)]
            self.assertEqual(sorted(future.result(timeout=30) for future in futures), [201, 409])
        self.assertEqual(Invitation.objects.filter(opportunity=opportunity, invitee=invitee, status=Invitation.Status.PENDING).count(), 1)

    def test_concurrent_acceptance_creates_one_application(self):
        organization = Organization.objects.create(name="Invitation concurrency", slug="invitation-concurrency")
        owner = User.objects.create_user(email="invitation-owner-concurrency@example.com", organization=organization)
        invitee = User.objects.create_user(email="invitation-invitee-concurrency@example.com", organization=organization)
        opportunity = Opportunity.objects.create(owner=owner, organization=organization, title="Concurrency", category="project", weekly_time_commitment_hours=1, status=Opportunity.Status.PUBLISHED)
        invitation = Invitation.objects.create(opportunity=opportunity, inviter=owner, invitee=invitee)
        barrier = Barrier(2)

        def accept():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(User.objects.get(pk=invitee.pk))
                barrier.wait(timeout=15)
                return client.post(f"/api/invitations/{invitation.pk}/accept/").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(accept) for _ in range(2)]
            self.assertEqual(sorted(future.result(timeout=30) for future in futures), [200, 400])
        self.assertEqual(Application.objects.filter(opportunity=opportunity, applicant=invitee).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=owner, event_type="invitation_accepted").count(), 1)
