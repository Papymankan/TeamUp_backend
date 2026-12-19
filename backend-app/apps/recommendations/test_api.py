import sys
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.opportunities.models import Opportunity
from apps.applications.models import Application
from apps.invitations.models import Invitation
from apps.recommendations.models import (
    OrganizationRecommendationState,
    Recommendation,
    RecommendationGeneration,
)
from apps.users.models import Organization, Profile, User


class RecommendationRetrievalAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.organization = Organization.objects.create(
            name="Recommendations",
            slug="recommendations-api",
        )
        self.member = self.make_member("member")
        self.owner = self.make_member("owner")
        self.other_member = self.make_member("other")
        self.opportunity_one = self.make_opportunity("One")
        self.opportunity_two = self.make_opportunity("Two")
        self.generation = self.make_generation(self.organization)
        self.state, _ = OrganizationRecommendationState.objects.get_or_create(
            organization=self.organization,
            defaults={
                "active_generation": self.generation,
                "recommendation_revision": 7,
                "processed_revision": 7,
            },
        )
        self.state.active_generation = self.generation
        self.state.recommendation_revision = 7
        self.state.processed_revision = 7
        self.state.save(
            update_fields=(
                "active_generation",
                "recommendation_revision",
                "processed_revision",
            )
        )
        Recommendation.objects.create(
            generation=self.generation,
            user=self.member,
            opportunity=self.opportunity_one,
            similarity_score=0.9,
            user_rank=2,
            opportunity_rank=2,
        )
        Recommendation.objects.create(
            generation=self.generation,
            user=self.member,
            opportunity=self.opportunity_two,
            similarity_score=0.8,
            user_rank=1,
        )
        Recommendation.objects.create(
            generation=self.generation,
            user=self.other_member,
            opportunity=self.opportunity_one,
            similarity_score=0.7,
            user_rank=4,
            opportunity_rank=1,
        )

    @staticmethod
    def make_member(name, organization=None):
        organization = organization or Organization.objects.get(
            slug="recommendations-api"
        )
        user = User.objects.create_user(
            email=f"{name}@recommendations.example",
            password="Secure-test-password-123!",
            organization=organization,
            email_verified=True,
            approval_status=User.ApprovalStatus.APPROVED,
        )
        Profile.objects.get_or_create(user=user)
        return user

    def make_opportunity(self, title, owner=None, organization=None, **fields):
        organization = organization or self.organization
        owner = owner or self.owner
        return Opportunity.objects.create(
            owner=owner,
            organization=organization,
            title=title,
            category="project",
            weekly_time_commitment_hours=2,
            status=Opportunity.Status.PUBLISHED,
            moderation_status=Opportunity.ModerationStatus.NORMAL,
            **fields,
        )

    @staticmethod
    def make_generation(organization, **fields):
        return RecommendationGeneration.objects.create(
            organization=organization,
            model_name="test-model",
            model_version="test-version",
            status=RecommendationGeneration.Status.ACTIVE,
            completed_at=timezone.now(),
            **fields,
        )

    def test_me_requires_authentication_and_eligible_member_role(self):
        response = self.client.get("/api/recommendations/me/opportunities/")
        self.assertEqual(response.status_code, 401)

        support = User.objects.create_user(
            email="support@recommendations.example",
            password="Secure-test-password-123!",
            organization=self.organization,
            role=User.Role.ORGANIZATION_SUPPORT,
        )
        admin = User.objects.create_superuser(
            email="admin@recommendations.example",
            password="Secure-test-password-123!",
        )
        for user in (support, admin):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user=user)
                response = self.client.get("/api/recommendations/me/opportunities/")
                self.assertEqual(response.status_code, 403)

    def test_me_returns_only_self_ranked_visible_opportunities_without_scores(self):
        self.client.force_authenticate(user=self.member)

        response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["rank"] for row in response.data["results"]], [1, 2])
        self.assertEqual(
            [row["opportunity"]["id"] for row in response.data["results"]],
            [self.opportunity_two.pk, self.opportunity_one.pk],
        )
        for row in response.data["results"]:
            self.assertNotIn("similarity_score", row)
            self.assertNotIn("email", row["opportunity"]["owner"])
        self.assertEqual(response.data["freshness"]["is_stale"], False)
        self.assertEqual(
            response.data["freshness"]["generated_at"],
            self.generation.completed_at,
        )

    def test_me_filters_ineligible_opportunity_owners_cross_org_and_invalid_ranks(self):
        suspended_owner = self.make_member("suspended-owner")
        suspended_opportunity = self.make_opportunity(
            "Suspended owner",
            owner=suspended_owner,
        )
        suspended_owner.moderation_status = User.ModerationStatus.SUSPENDED
        suspended_owner.suspended_until = timezone.now() + timedelta(days=1)
        suspended_owner.save()
        Recommendation.objects.create(
            generation=self.generation,
            user=self.member,
            opportunity=suspended_opportunity,
            similarity_score=0.6,
            user_rank=3,
        )
        null_rank_opportunity = self.make_opportunity("Null rank")
        Recommendation.objects.create(
            generation=self.generation,
            user=self.member,
            opportunity=null_rank_opportunity,
            similarity_score=0.6,
            opportunity_rank=4,
        )
        rank_31_opportunity = self.make_opportunity("Rank 31")
        Recommendation.objects.create(
            generation=self.generation,
            user=self.member,
            opportunity=rank_31_opportunity,
            similarity_score=0.6,
            user_rank=31,
        )
        other_organization = Organization.objects.create(
            name="Other",
            slug="recommendations-other",
        )
        other_owner = self.make_member("other-owner", other_organization)
        other_opportunity = self.make_opportunity(
            "Other organization",
            owner=other_owner,
            organization=other_organization,
        )
        Recommendation.objects.create(
            generation=self.generation,
            user=self.member,
            opportunity=other_opportunity,
            similarity_score=0.6,
            user_rank=4,
        )
        self.client.force_authenticate(user=self.member)

        response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 200)
        returned_ids = [row["opportunity"]["id"] for row in response.data["results"]]
        self.assertEqual(returned_ids, [self.opportunity_two.pk, self.opportunity_one.pk])
        self.assertNotIn(suspended_opportunity.pk, returned_ids)
        self.assertNotIn(null_rank_opportunity.pk, returned_ids)
        self.assertNotIn(rank_31_opportunity.pk, returned_ids)
        self.assertNotIn(other_opportunity.pk, returned_ids)

    def test_me_does_not_live_filter_application_status(self):
        from apps.applications.models import Application

        Application.objects.create(
            opportunity=self.opportunity_one,
            applicant=self.member,
            status=Application.Status.PENDING,
        )
        self.client.force_authenticate(user=self.member)

        response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            self.opportunity_one.pk,
            [row["opportunity"]["id"] for row in response.data["results"]],
        )

    def test_missing_or_null_active_pointer_returns_empty_without_creating_state(self):
        self.client.force_authenticate(user=self.member)
        self.state.active_generation = None
        self.state.save(update_fields=("active_generation",))

        response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertTrue(
            OrganizationRecommendationState.objects.filter(
                organization=self.organization
            ).exists()
        )
        self.state.delete()
        response = self.client.get("/api/recommendations/me/opportunities/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertFalse(
            OrganizationRecommendationState.objects.filter(
                organization=self.organization
            ).exists()
        )

    def test_inconsistent_active_pointer_fails_closed_instead_of_falling_back(self):
        self.generation.status = RecommendationGeneration.Status.SUPERSEDED
        self.generation.save(update_fields=("status",))
        self.make_generation(self.organization)
        self.client.force_authenticate(user=self.member)

        response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 500)

    def test_stale_recommendations_are_returned_with_revision_freshness(self):
        self.state.recommendation_revision += 1
        self.state.save(update_fields=("recommendation_revision",))
        self.client.force_authenticate(user=self.member)

        with patch.dict(
            sys.modules,
            {
                "worker": None,
                "worker.services": None,
                "sentence_transformers": None,
            },
        ):
            response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["freshness"]["is_stale"])
        self.assertEqual(response.data["count"], 2)

    def test_inactive_organization_returns_empty_recommendations(self):
        self.organization.is_active = False
        self.organization.save(update_fields=("is_active", "updated_at"))
        self.client.force_authenticate(user=self.member)

        response = self.client.get("/api/recommendations/me/opportunities/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertIsNone(response.data["freshness"]["generated_at"])

    def test_reverse_endpoint_returns_empty_without_pointer_or_for_inactive_org(self):
        self.client.force_authenticate(user=self.owner)
        self.state.active_generation = None
        self.state.save(update_fields=("active_generation",))
        url = f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"

        no_generation = self.client.get(url)
        self.assertEqual(no_generation.status_code, 200)
        self.assertEqual(no_generation.data["count"], 0)

        self.state.active_generation = self.generation
        self.state.save(update_fields=("active_generation",))
        self.organization.is_active = False
        self.organization.save(update_fields=("is_active", "updated_at"))
        inactive = self.client.get(url)
        self.assertEqual(inactive.status_code, 200)
        self.assertEqual(inactive.data["count"], 0)

    def test_opportunity_owner_can_get_ranked_public_users(self):
        unauthenticated = self.client.get(
            f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        )
        self.assertEqual(unauthenticated.status_code, 401)
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(
            f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["rank"] for row in response.data["results"]], [1, 2])
        self.assertEqual(
            [row["user"]["id"] for row in response.data["results"]],
            [self.other_member.pk, self.member.pk],
        )
        for row in response.data["results"]:
            self.assertNotIn("similarity_score", row)
            self.assertNotIn("email", row["user"])
            self.assertNotIn("password", row["user"])
            self.assertNotIn("moderation_status", row["user"])

    def test_recommended_user_relationships(self):
        self.client.force_authenticate(user=self.owner)
        url = f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        def relationships():
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            return {row["user"]["id"]: row["relationship"]["status"] for row in response.data["results"]}
        self.assertEqual(relationships()[self.member.pk], "not_invited")
        invitation = Invitation.objects.create(opportunity=self.opportunity_one, inviter=self.owner, invitee=self.member)
        self.assertEqual(relationships()[self.member.pk], "invitation_pending")
        invitation.status = Invitation.Status.DECLINED
        invitation.save()
        self.assertEqual(relationships()[self.member.pk], "invitation_declined")
        application = Application.objects.create(opportunity=self.opportunity_one, applicant=self.member)
        self.assertEqual(relationships()[self.member.pk], "already_applied")
        invitation.status = Invitation.Status.ACCEPTED
        invitation.save()
        self.assertEqual(relationships()[self.member.pk], "invitation_accepted")
        application.delete()

    def test_recommended_users_rejects_nonowners_support_and_cross_org_members(self):
        support = User.objects.create_user(
            email="support-endpoint@recommendations.example",
            password="Secure-test-password-123!",
            organization=self.organization,
            role=User.Role.ORGANIZATION_SUPPORT,
        )
        self.client.force_authenticate(user=self.other_member)
        response = self.client.get(
            f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        )
        self.assertEqual(response.status_code, 403)

        self.client.force_authenticate(user=support)
        response = self.client.get(
            f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        )
        self.assertEqual(response.status_code, 403)

        other_organization = Organization.objects.create(
            name="Tenant",
            slug="recommendations-tenant",
        )
        other_owner = self.make_member("tenant-owner", other_organization)
        other_opportunity = self.make_opportunity(
            "Tenant opportunity",
            owner=other_owner,
            organization=other_organization,
        )
        self.client.force_authenticate(user=self.member)
        response = self.client.get(
            f"/api/opportunities/{other_opportunity.pk}/recommended-users/"
        )
        self.assertEqual(response.status_code, 404)

    def test_recommended_users_filters_ineligible_users_and_preserves_rank_gaps(self):
        self.other_member.moderation_status = User.ModerationStatus.SUSPENDED
        self.other_member.suspended_until = timezone.now() + timedelta(days=1)
        self.other_member.save()
        rank_31_user = self.make_member("rank-31")
        Recommendation.objects.create(
            generation=self.generation,
            user=rank_31_user,
            opportunity=self.opportunity_one,
            similarity_score=0.4,
            user_rank=31,
            opportunity_rank=31,
        )
        null_rank_user = self.make_member("null-rank")
        Recommendation.objects.create(
            generation=self.generation,
            user=null_rank_user,
            opportunity=self.opportunity_one,
            similarity_score=0.3,
            user_rank=3,
        )
        self.client.force_authenticate(user=self.owner)

        response = self.client.get(
            f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(row["rank"], row["user"]["id"]) for row in response.data["results"]],
            [(2, self.member.pk)],
        )

    def test_global_admin_can_read_other_active_organizations(self):
        other_organization = Organization.objects.create(
            name="Global target",
            slug="recommendations-global-target",
        )
        owner = self.make_member("global-owner", other_organization)
        candidate = self.make_member("global-candidate", other_organization)
        opportunity = self.make_opportunity(
            "Global opportunity",
            owner=owner,
            organization=other_organization,
        )
        generation = self.make_generation(other_organization)
        state, _ = OrganizationRecommendationState.objects.get_or_create(
            organization=other_organization,
            defaults={
                "active_generation": generation,
                "recommendation_revision": 1,
                "processed_revision": 1,
            },
        )
        state.active_generation = generation
        state.recommendation_revision = 1
        state.processed_revision = 1
        state.save(
            update_fields=(
                "active_generation",
                "recommendation_revision",
                "processed_revision",
            )
        )
        Recommendation.objects.create(
            generation=generation,
            user=candidate,
            opportunity=opportunity,
            similarity_score=0.8,
            opportunity_rank=1,
        )
        Recommendation.objects.create(
            generation=generation,
            user=self.member,
            opportunity=opportunity,
            similarity_score=0.9,
            opportunity_rank=2,
        )
        admin = User.objects.create_superuser(
            email="global-admin@recommendations.example",
            password="Secure-test-password-123!",
        )
        self.client.force_authenticate(user=admin)

        response = self.client.get(
            f"/api/opportunities/{opportunity.pk}/recommended-users/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["user"]["id"], candidate.pk)
        self.assertEqual(response.data["count"], 1)

    def test_ineligible_opportunity_owner_is_hidden_from_reverse_endpoint(self):
        self.owner.moderation_status = User.ModerationStatus.SUSPENDED
        self.owner.suspended_until = timezone.now() + timedelta(days=1)
        self.owner.save()
        self.client.force_authenticate(
            user=User.objects.create_superuser(
                email="visibility-admin@recommendations.example",
                password="Secure-test-password-123!",
            )
        )

        response = self.client.get(
            f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"
        )

        self.assertEqual(response.status_code, 404)

    def test_query_count_does_not_grow_with_recommended_user_count(self):
        self.client.force_authenticate(user=self.owner)
        url = f"/api/opportunities/{self.opportunity_one.pk}/recommended-users/"

        with CaptureQueriesContext(connection) as one_user_queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        extra_user = self.make_member("extra")
        Recommendation.objects.create(
            generation=self.generation,
            user=extra_user,
            opportunity=self.opportunity_one,
            similarity_score=0.5,
            opportunity_rank=3,
        )
        with CaptureQueriesContext(connection) as three_user_queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(one_user_queries), len(three_user_queries))

