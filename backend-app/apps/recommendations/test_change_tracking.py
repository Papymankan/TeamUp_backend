from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.opportunities.models import Opportunity
from apps.recommendations.models import OrganizationRecommendationState, UserRecommendationState, OpportunityRecommendationState
from apps.recommendations.services.change_tracking import capture_organization_revision, mark_organization_recommendations_dirty, mark_revision_processed
from apps.users.models import Interest, Organization, PortfolioItem, Skill, User, UserInterest, UserSkill


class ChangeTrackingTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Tracking", slug="tracking")
        self.user = User.objects.create_user(email="tracking@example.com", organization=self.organization)
        self.opportunity = Opportunity.objects.create(owner=self.user, organization=self.organization, title="Example", category="project", weekly_time_commitment_hours=2)
        self.skill = Skill.objects.create(name="Testing")
        self.interest = Interest.objects.create(name="Research")
        UserRecommendationState.objects.filter(user=self.user).update(embedding_needs_regeneration=False, recommendations_need_recalculation=False)
        OpportunityRecommendationState.objects.filter(opportunity=self.opportunity).update(embedding_needs_regeneration=False, recommendations_need_recalculation=False)

    def org_revision(self):
        return OrganizationRecommendationState.objects.get(organization=self.organization).recommendation_revision

    def test_new_organization_creates_recommendation_state(self):
        organization = Organization.objects.create(
            name="State initialized",
            slug="state-initialized",
        )

        state = OrganizationRecommendationState.objects.get(organization=organization)

        self.assertGreater(state.recommendation_revision, 0)
        self.assertEqual(state.processed_revision, 0)

    def test_new_user_and_opportunity_create_recommendation_states(self):
        user = User.objects.create_user(
            email="new-state-user@example.com",
            organization=self.organization,
        )
        opportunity = Opportunity.objects.create(
            owner=user,
            organization=self.organization,
            title="New state opportunity",
            category="project",
            weekly_time_commitment_hours=2,
        )

        self.assertTrue(UserRecommendationState.objects.filter(user=user).exists())
        self.assertTrue(
            OpportunityRecommendationState.objects.filter(
                opportunity=opportunity
            ).exists()
        )

    def user_state(self):
        return UserRecommendationState.objects.get(user=self.user)

    def opportunity_state(self):
        return OpportunityRecommendationState.objects.get(opportunity=self.opportunity)

    def test_profile_semantics_and_hours(self):
        profile = self.user.profile
        profile.weekly_available_hours = 4
        profile.save()
        self.assertFalse(self.user_state().embedding_needs_regeneration)
        self.assertTrue(self.user_state().recommendations_need_recalculation)
        profile.bio = "New research"
        profile.save()
        self.assertTrue(self.user_state().embedding_needs_regeneration)

    def test_eligibility_change_preserves_pending_embedding(self):
        UserRecommendationState.objects.filter(user=self.user).update(embedding_needs_regeneration=True)
        before = self.user_state().source_revision
        self.user.profile.weekly_available_hours = 5
        self.user.profile.save()
        state = self.user_state()
        self.assertTrue(state.embedding_needs_regeneration)
        self.assertTrue(state.recommendations_need_recalculation)
        self.assertEqual(state.source_revision, before + 1)

    def test_m2m_set_tracks_only_actual_changes(self):
        second = Skill.objects.create(name="Another skill")
        self.opportunity.skills.add(self.skill)
        before = self.opportunity_state().source_revision
        self.opportunity.skills.set([self.skill])
        self.assertEqual(self.opportunity_state().source_revision, before)
        self.opportunity.skills.set([second])
        self.assertEqual(self.opportunity_state().source_revision, before + 2)

    def test_unrelated_user_save_does_not_invalidate(self):
        revision = self.org_revision()
        self.user.set_password("another-password")
        self.user.save(update_fields=["password"])
        self.assertEqual(self.org_revision(), revision)
        self.assertFalse(self.user_state().embedding_needs_regeneration)

    def test_associations_and_portfolio(self):
        user_skill = UserSkill.objects.create(user=self.user, skill=self.skill)
        before = self.user_state().source_revision
        user_skill.proficiency_level = "advanced"
        user_skill.save()
        user_skill.delete()
        user_interest = UserInterest.objects.create(user=self.user, interest=self.interest)
        user_interest.delete()
        item = PortfolioItem.objects.create(profile=self.user.profile, title="Project")
        item.description = "Changed"
        item.save()
        item.delete()
        self.assertGreaterEqual(self.user_state().source_revision, before + 6)
        self.assertTrue(self.user_state().embedding_needs_regeneration)

    def test_opportunity_scalar_classification(self):
        self.opportunity.weekly_time_commitment_hours = 3
        self.opportunity.save()
        self.assertFalse(self.opportunity_state().embedding_needs_regeneration)
        self.opportunity.status = "published"
        self.opportunity.save()
        self.assertFalse(self.opportunity_state().embedding_needs_regeneration)
        self.opportunity.title = "Changed"
        self.opportunity.save()
        self.assertTrue(self.opportunity_state().embedding_needs_regeneration)

    def test_m2m_forward_reverse_and_clear(self):
        self.opportunity.skills.add(self.skill)
        first = self.opportunity_state().source_revision
        self.skill.opportunities.remove(self.opportunity)
        self.opportunity.interests.set([self.interest])
        self.interest.opportunities.clear()
        self.assertEqual(self.opportunity_state().source_revision, first + 3)
        self.assertTrue(self.opportunity_state().embedding_needs_regeneration)

    def test_application_only_invalidates_organization(self):
        revision = self.org_revision()
        application = Application.objects.create(opportunity=self.opportunity, applicant=self.user)
        application.status = Application.Status.WITHDRAWN
        application.save()
        self.assertEqual(self.org_revision(), revision + 2)
        self.assertFalse(self.user_state().embedding_needs_regeneration)
        self.assertFalse(self.opportunity_state().embedding_needs_regeneration)

    def test_revision_capture_preserves_later_change(self):
        captured = capture_organization_revision(self.organization.pk)
        self.opportunity.status = "published"
        self.opportunity.save()
        mark_revision_processed(self.organization.pk, captured)
        state = OrganizationRecommendationState.objects.get(organization=self.organization)
        self.assertEqual(state.processed_revision, captured)
        self.assertGreater(state.recommendation_revision, state.processed_revision)

    def test_atomic_rollback_of_scalar_and_relationship_changes(self):
        revision = self.org_revision()
        source_revision = self.opportunity_state().source_revision
        try:
            with transaction.atomic():
                self.opportunity.title = "Rollback"
                self.opportunity.save()
                self.opportunity.skills.add(self.skill)
                raise ValueError("rollback")
        except ValueError:
            pass
        self.assertEqual(self.org_revision(), revision)
        self.assertEqual(self.opportunity_state().source_revision, source_revision)
        self.assertFalse(self.opportunity.skills.exists())

    def test_deletion_retains_organization_revision(self):
        revision = self.org_revision()
        opportunity_id = self.opportunity.pk
        self.opportunity.delete()
        self.assertGreater(self.org_revision(), revision)
        self.assertFalse(OpportunityRecommendationState.objects.filter(opportunity_id=opportunity_id).exists())

    def test_organization_move_invalidates_both(self):
        other = Organization.objects.create(name="Other", slug="tracking-other")
        old_revision = self.org_revision()
        self.opportunity.organization = other
        self.opportunity.save()
        self.assertGreater(self.org_revision(), old_revision)
        self.assertGreater(OrganizationRecommendationState.objects.get(organization=other).recommendation_revision, 0)

    def test_user_queryset_deletion_does_not_recreate_state(self):
        other_user = User.objects.create_user(email="delete@example.com", organization=self.organization)
        UserSkill.objects.create(user=other_user, skill=self.skill)
        before = self.org_revision()
        user_id = other_user.pk
        User.objects.filter(pk=user_id).delete()
        self.assertGreater(self.org_revision(), before)
        self.assertFalse(UserRecommendationState.objects.filter(user_id=user_id).exists())

    def test_revision_processing_is_monotonic(self):
        revision = capture_organization_revision(self.organization.pk)
        mark_revision_processed(self.organization.pk, revision)
        with self.assertRaises(ValueError):
            mark_revision_processed(self.organization.pk, revision - 1)
        state = OrganizationRecommendationState.objects.get(organization=self.organization)
        self.assertEqual(state.processed_revision, revision)
        with self.assertRaises(ValueError):
            mark_revision_processed(self.organization.pk, revision + 1)

    def test_catalog_rename_invalidates_linked_entities(self):
        UserSkill.objects.create(user=self.user, skill=self.skill)
        self.opportunity.skills.add(self.skill)
        before_user = self.user_state().source_revision
        before_opportunity = self.opportunity_state().source_revision
        self.skill.name = "Updated skill"
        self.skill.save()
        self.assertGreater(self.user_state().source_revision, before_user)
        self.assertGreater(self.opportunity_state().source_revision, before_opportunity)

    def test_tracking_failure_rolls_back_source_save(self):
        old_title = self.opportunity.title
        self.opportunity.title = "Must roll back"
        with patch("apps.recommendations.signals.mark_opportunity_dirty", side_effect=RuntimeError("tracking failure")):
            with self.assertRaises(RuntimeError):
                self.opportunity.save()
        self.opportunity.refresh_from_db()
        self.assertEqual(self.opportunity.title, old_title)

    def test_organization_bulk_activation_tracks_users(self):
        admin = User.objects.create_superuser(email="admin@example.com", password="test-password")
        client = APIClient()
        client.force_authenticate(admin)
        before = self.user_state().source_revision
        before_organization_revision = self.org_revision()
        response = client.post(
            f"/api/admin/organizations/{self.organization.pk}/deactivate/",
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.org_revision(), before_organization_revision + 1)
        self.assertGreater(self.user_state().source_revision, before)
        self.assertFalse(self.user_state().embedding_needs_regeneration)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

        response = client.post(
            f"/api/admin/organizations/{self.organization.pk}/activate/",
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.org_revision(), before_organization_revision + 2)
        self.assertGreater(self.user_state().source_revision, before)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_suspension_expiry_bulk_update_tracks_user(self):
        self.user.moderation_status = User.ModerationStatus.SUSPENDED
        self.user.suspended_until = timezone.now() + timedelta(hours=1)
        self.user.save()
        UserRecommendationState.objects.filter(user=self.user).update(embedding_needs_regeneration=False, recommendations_need_recalculation=False)
        before = self.user_state().source_revision
        self.assertTrue(self.user.reconcile_suspension_expiration(now=timezone.now() + timedelta(hours=2), save=True))
        self.assertGreater(self.user_state().source_revision, before)
        self.assertFalse(self.user_state().embedding_needs_regeneration)


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row-level concurrency")
class OrganizationRevisionConcurrencyTests(TransactionTestCase):
    def test_concurrent_increments_are_not_lost(self):
        organization = Organization.objects.create(name="Concurrency", slug="concurrency")
        before = OrganizationRecommendationState.objects.get(
            organization=organization
        ).recommendation_revision
        barrier = Barrier(2)

        def increment():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                mark_organization_recommendations_dirty(organization.pk)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(lambda _: increment(), range(2)))
        state = OrganizationRecommendationState.objects.get(organization=organization)
        self.assertEqual(state.recommendation_revision, before + 2)
