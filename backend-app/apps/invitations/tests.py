from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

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
