from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.applications.models import Application
from apps.opportunities.models import Opportunity
from apps.recommendations.models import (
    OpportunityRecommendationState,
    OrganizationRecommendationState,
    Recommendation,
    RecommendationGeneration,
    UserRecommendationState,
)
from worker.services.candidate_filtering import get_eligible_candidate_pairs
from apps.users.models import Interest, Organization, Skill, User, UserInterest, UserSkill


class CandidateFilteringTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Candidates", slug="candidates")
        self.user = User.objects.create_user(email="candidate@example.com", organization=self.organization)
        self.owner = User.objects.create_user(email="owner@example.com", organization=self.organization)
        self.user.profile.weekly_available_hours = Decimal("5.00")
        self.user.profile.save()
        self.opportunity = Opportunity.objects.create(
            owner=self.owner, organization=self.organization, title="Project", category="project",
            weekly_time_commitment_hours=Decimal("5.00"), status=Opportunity.Status.PUBLISHED,
        )
        self.skill = Skill.objects.create(name="Candidate skill")
        self.interest = Interest.objects.create(name="Candidate interest")
        UserSkill.objects.create(user=self.user, skill=self.skill)
        self.opportunity.skills.add(self.skill)

    def pairs(self, organization=None):
        return list(get_eligible_candidate_pairs((organization or self.organization).pk, chunk_size=1))

    def test_shared_skill_and_equal_hours(self):
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_eligible_owner_preserves_candidate_pair(self):
        self.assertTrue(self.owner.is_active)
        self.assertTrue(self.owner.email_verified)
        self.assertEqual(self.owner.approval_status, User.ApprovalStatus.APPROVED)
        self.assertEqual(self.owner.moderation_status, User.ModerationStatus.ACTIVE)
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_inactive_owner_excluded(self):
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertEqual(self.pairs(), [])

    def test_unverified_owner_excluded(self):
        self.owner.email_verified = False
        self.owner.save()
        self.assertEqual(self.pairs(), [])

    def test_unapproved_owner_excluded(self):
        self.owner.approval_status = User.ApprovalStatus.PENDING
        self.owner.save()
        self.assertEqual(self.pairs(), [])

    def test_moderated_owner_excluded(self):
        self.owner.moderation_status = User.ModerationStatus.SUSPENDED
        self.owner.suspended_until = timezone.now() + timedelta(days=1)
        self.owner.save()
        self.assertEqual(self.pairs(), [])

    def test_owner_without_profile_remains_eligible(self):
        self.owner.profile.delete()
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_unspecified_hours_pass_availability_filter(self):
        self.user.profile.weekly_available_hours = None
        self.user.profile.save()
        self.opportunity.weekly_time_commitment_hours = Decimal("168.00")
        self.opportunity.save()
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_zero_hours_only_passes_zero_commitment(self):
        self.user.profile.weekly_available_hours = Decimal("0.00")
        self.user.profile.save()
        self.assertEqual(self.pairs(), [])

        self.opportunity.weekly_time_commitment_hours = Decimal("0.00")
        self.opportunity.save()
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_positive_hours_respect_commitment_limit(self):
        self.user.profile.weekly_available_hours = Decimal("5.00")
        self.user.profile.save()
        self.opportunity.weekly_time_commitment_hours = Decimal("5.00")
        self.opportunity.save()
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

        self.opportunity.weekly_time_commitment_hours = Decimal("5.01")
        self.opportunity.save()
        self.assertEqual(self.pairs(), [])

    def test_shared_interest_without_skill(self):
        self.opportunity.skills.clear()
        UserInterest.objects.create(user=self.user, interest=self.interest)
        self.opportunity.interests.add(self.interest)
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_no_overlap_or_empty_relations(self):
        self.opportunity.skills.clear()
        self.assertEqual(self.pairs(), [])
        other = Skill.objects.create(name="Unrelated")
        self.opportunity.skills.add(other)
        self.assertEqual(self.pairs(), [])

    def test_multiple_matches_return_one_pair_and_one_query(self):
        second_skill = Skill.objects.create(name="Second skill")
        UserSkill.objects.create(user=self.user, skill=second_skill)
        self.opportunity.skills.add(second_skill)
        UserInterest.objects.create(user=self.user, interest=self.interest)
        self.opportunity.interests.add(self.interest)
        with self.assertNumQueries(1):
            self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_insufficient_hours_and_missing_profile(self):
        self.user.profile.weekly_available_hours = Decimal("4.99")
        self.user.profile.save()
        self.assertEqual(self.pairs(), [])
        self.user.profile.delete()
        self.assertEqual(self.pairs(), [])

    def test_unverified_or_unapproved_user_excluded(self):
        self.user.email_verified = False
        self.user.save()
        self.assertEqual(self.pairs(), [])
        self.user.email_verified = True
        self.user.approval_status = User.ApprovalStatus.PENDING
        self.user.save()
        self.assertEqual(self.pairs(), [])

    def test_inactive_organization_and_nonmember_excluded(self):
        self.organization.is_active = False
        self.organization.save()
        self.assertEqual(self.pairs(), [])
        self.organization.is_active = True
        self.organization.save()
        self.user.role = User.Role.ORGANIZATION_SUPPORT
        self.user.save()
        self.assertEqual(self.pairs(), [])

    def test_inactive_suspended_and_banned_user_excluded(self):
        self.user.is_active = False
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.pairs(), [])
        self.user.moderation_status = User.ModerationStatus.SUSPENDED
        self.user.suspended_until = timezone.now() + timedelta(days=1)
        self.user.save()
        self.assertEqual(self.pairs(), [])
        self.user.moderation_status = User.ModerationStatus.BANNED
        self.user.suspended_until = None
        self.user.save()
        self.assertEqual(self.pairs(), [])

    def test_unpublished_or_suspended_opportunity_excluded(self):
        for status in (Opportunity.Status.DRAFT, Opportunity.Status.CLOSED):
            self.opportunity.status = status
            self.opportunity.save()
            self.assertEqual(self.pairs(), [])
        self.opportunity.status = Opportunity.Status.PUBLISHED
        self.opportunity.moderation_status = Opportunity.ModerationStatus.SUSPENDED
        self.opportunity.save()
        self.assertEqual(self.pairs(), [])

    def test_owner_excluded_only_from_own_opportunity(self):
        self.opportunity.owner = self.user
        self.opportunity.save()
        other = Opportunity.objects.create(owner=self.owner, organization=self.organization, title="Other", category="project", weekly_time_commitment_hours=1, status=Opportunity.Status.PUBLISHED)
        other.skills.add(self.skill)
        self.assertEqual(self.pairs(), [(self.user.pk, other.pk)])

    def test_application_statuses(self):
        application = Application.objects.create(applicant=self.user, opportunity=self.opportunity)
        for status in (Application.Status.PENDING, Application.Status.ACCEPTED, Application.Status.REJECTED):
            application.status = status
            application.save()
            self.assertEqual(self.pairs(), [])
        application.status = Application.Status.WITHDRAWN
        application.save()
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])
        Application.objects.create(applicant=self.user, opportunity=self.opportunity, status=Application.Status.PENDING)
        self.assertEqual(self.pairs(), [])

    def test_organization_isolation_with_overlapping_skills(self):
        other_org = Organization.objects.create(name="Other", slug="other-candidates")
        other_user = User.objects.create_user(email="other@example.com", organization=other_org)
        other_user.profile.weekly_available_hours = 5
        other_user.profile.save()
        UserSkill.objects.create(user=other_user, skill=self.skill)
        other_opportunity = Opportunity.objects.create(owner=other_user, organization=other_org, title="Other", category="project", weekly_time_commitment_hours=1, status=Opportunity.Status.PUBLISHED)
        other_opportunity.skills.add(self.skill)
        other_candidate = User.objects.create_user(email="other-candidate@example.com", organization=other_org)
        other_candidate.profile.weekly_available_hours = 5
        other_candidate.profile.save()
        UserSkill.objects.create(user=other_candidate, skill=self.skill)
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])
        self.assertEqual(self.pairs(other_org), [(other_candidate.pk, other_opportunity.pk)])

    def test_opportunity_with_owner_from_another_organization_is_excluded(self):
        other_org = Organization.objects.create(
            name="Other owner organization",
            slug="other-owner-organization",
        )
        other_owner = User.objects.create_user(
            email="other-owner@example.com",
            organization=other_org,
        )
        mismatched_opportunity = Opportunity.objects.create(
            owner=other_owner,
            organization=self.organization,
            title="Mismatched owner",
            category="project",
            weekly_time_commitment_hours=1,
            status=Opportunity.Status.PUBLISHED,
        )
        mismatched_opportunity.skills.add(self.skill)
        self.assertEqual(self.pairs(), [(self.user.pk, self.opportunity.pk)])

    def test_filters_apply_to_same_opportunity(self):
        self.opportunity.skills.clear()
        draft = Opportunity.objects.create(owner=self.owner, organization=self.organization, title="Draft", category="project", weekly_time_commitment_hours=1, status=Opportunity.Status.DRAFT)
        draft.skills.add(self.skill)
        self.assertEqual(self.pairs(), [])

    def test_query_is_read_only_and_preserves_published_recommendation(self):
        generation = RecommendationGeneration.objects.create(organization=self.organization, model_name="model", model_version="version", status=RecommendationGeneration.Status.ACTIVE)
        recommendation = Recommendation.objects.create(generation=generation, user=self.user, opportunity=self.opportunity, similarity_score=0.5)
        Application.objects.create(applicant=self.user, opportunity=self.opportunity)
        user_states = list(UserRecommendationState.objects.values_list())
        opportunity_states = list(OpportunityRecommendationState.objects.values_list())
        organization_states = list(OrganizationRecommendationState.objects.values_list())
        self.assertEqual(self.pairs(), [])
        self.assertEqual(list(UserRecommendationState.objects.values_list()), user_states)
        self.assertEqual(list(OpportunityRecommendationState.objects.values_list()), opportunity_states)
        self.assertEqual(list(OrganizationRecommendationState.objects.values_list()), organization_states)
        self.assertTrue(Recommendation.objects.filter(pk=recommendation.pk).exists())
        self.assertEqual(Recommendation.objects.count(), 1)
        self.assertEqual(RecommendationGeneration.objects.count(), 1)

    def test_requires_organization_and_positive_chunk_size(self):
        with self.assertRaises(ValueError):
            get_eligible_candidate_pairs(None)
        with self.assertRaises(ValueError):
            get_eligible_candidate_pairs(self.organization.pk, chunk_size=0)
