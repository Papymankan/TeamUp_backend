from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import skipUnless

from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase

from apps.recommendations.models import (
    OpportunityEmbedding,
    OpportunityRecommendationState,
    OrganizationRecommendationState,
    UserEmbedding,
    UserRecommendationState,
)
from worker.services.embedding_generation import (
    RecommendationStateMissing,
    generate_opportunity_embedding,
    generate_user_embedding,
)
from worker.services.generation import GenerationError, bootstrap_organization
from worker.tests.test_embeddings import FakeProvider
from apps.opportunities.models import Opportunity
from apps.users.models import Interest, Organization, Profile, Skill, User


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class EmbeddingPostgresConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Embedding concurrency", slug="embedding-concurrency")
        self.user = User.objects.create_user(email="concurrency@example.com", organization=self.organization)
        self.opportunity = Opportunity.objects.create(
            owner=self.user,
            organization=self.organization,
            title="Concurrency opportunity",
            description="Original opportunity description",
            category="project",
            weekly_time_commitment_hours=2,
        )

    def run_paused(self, action, provider=None, generate=None):
        entered = Event()
        release = Event()
        provider = provider or FakeProvider()
        generate = generate or (
            lambda active_provider: generate_user_embedding(
                self.user.pk,
                active_provider,
            )
        )

        def pause():
            entered.set()
            if not release.wait(15):
                raise TimeoutError("Provider was not released")

        provider.callback = pause

        def worker():
            close_old_connections()
            try:
                return generate(provider)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(worker)
            try:
                self.assertTrue(entered.wait(15), "Inference did not start")
                action()
            finally:
                release.set()
            return future.result(timeout=15)

    def state(self):
        return UserRecommendationState.objects.get(user=self.user)

    def test_source_change_during_inference_discards_stale_vector(self):
        def change():
            profile = self.user.profile
            profile.bio = "changed during inference"
            profile.save()

        self.assertEqual(self.run_paused(change), "stale")
        self.assertTrue(self.state().embedding_needs_regeneration)
        self.assertFalse(UserEmbedding.objects.filter(user=self.user).exists())

    def test_opportunity_change_during_inference_discards_stale_vector(self):
        def change():
            self.opportunity.description = "Changed during inference"
            self.opportunity.save(update_fields=("description", "updated_at"))

        result = self.run_paused(
            change,
            generate=lambda provider: generate_opportunity_embedding(
                self.opportunity.pk,
                provider,
            ),
        )

        self.assertEqual(result, "stale")
        self.assertTrue(
            OpportunityRecommendationState.objects.get(
                opportunity=self.opportunity
            ).embedding_needs_regeneration
        )
        self.assertFalse(
            OpportunityEmbedding.objects.filter(
                opportunity=self.opportunity
            ).exists()
        )

    def test_skill_and_interest_changes_during_inference_discard_stale_vectors(self):
        relation_values = (
            ("skills", Skill, "Distributed systems"),
            ("interests", Interest, "Research"),
        )
        for relation, model, name in relation_values:
            with self.subTest(relation=relation):
                item = model.objects.create(name=name)

                def change():
                    getattr(self.opportunity, relation).add(item)

                result = self.run_paused(
                    change,
                    generate=lambda provider: generate_opportunity_embedding(
                        self.opportunity.pk,
                        provider,
                    ),
                )

                self.assertEqual(result, "stale")
                state = OpportunityRecommendationState.objects.get(
                    opportunity=self.opportunity
                )
                self.assertTrue(state.embedding_needs_regeneration)
                self.assertFalse(
                    OpportunityEmbedding.objects.filter(
                        opportunity=self.opportunity
                    ).exists()
                )

    def test_missing_state_fails_closed_while_backend_holds_source_lock(self):
        UserRecommendationState.objects.filter(user=self.user).delete()
        locked = Event()
        release = Event()

        def backend_update():
            close_old_connections()
            try:
                with transaction.atomic():
                    User.objects.select_for_update().get(pk=self.user.pk)
                    locked.set()
                    if not release.wait(15):
                        raise TimeoutError("Backend update was not released")
                    profile = Profile.objects.get(user_id=self.user.pk)
                    profile.bio = "Updated with source row locked"
                    profile.save(update_fields=("bio",))
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(backend_update)
            try:
                self.assertTrue(locked.wait(15))
                with self.assertRaisesRegex(GenerationError, "quiesced"):
                    bootstrap_organization(self.organization.pk)
                with self.assertRaisesRegex(
                    RecommendationStateMissing,
                    "state preflight",
                ):
                    generate_user_embedding(self.user.pk, FakeProvider())
            finally:
                release.set()
            future.result(timeout=15)

        self.assertTrue(UserRecommendationState.objects.filter(user=self.user).exists())
        self.assertTrue(
            UserRecommendationState.objects.get(
                user=self.user
            ).embedding_needs_regeneration
        )

    def test_older_attempt_cannot_overwrite_newer_or_clear_pending(self):
        def newer_then_change():
            newer = FakeProvider()
            newer.model_version = "newer"
            self.assertEqual(generate_user_embedding(self.user.pk, newer), "generated")
            profile = self.user.profile
            profile.bio = "changed after newer generation"
            profile.save()

        self.assertEqual(self.run_paused(newer_then_change), "stale")
        self.assertEqual(UserEmbedding.objects.get(user=self.user).model_version, "newer")
        self.assertTrue(self.state().embedding_needs_regeneration)

    def test_older_attempt_does_not_overwrite_competing_model_at_same_revision(self):
        def newer():
            provider = FakeProvider()
            provider.model_version = "newer"
            self.assertEqual(generate_user_embedding(self.user.pk, provider), "generated")

        self.assertEqual(self.run_paused(newer), "stale")
        self.assertEqual(UserEmbedding.objects.get(user=self.user).model_version, "newer")
        self.assertFalse(self.state().embedding_needs_regeneration)

    def test_eligibility_change_during_refresh_preserves_existing_vector(self):
        original = FakeProvider()
        self.assertEqual(generate_user_embedding(self.user.pk, original), "generated")
        old_hash = UserEmbedding.objects.get(user=self.user).source_hash
        replacement = FakeProvider()
        replacement.model_version = "new-version"

        def change():
            profile = self.user.profile
            profile.weekly_available_hours = 4
            profile.save()

        self.assertEqual(self.run_paused(change, replacement), "stale")
        self.assertEqual(UserEmbedding.objects.get(user=self.user).source_hash, old_hash)
        self.assertTrue(self.state().embedding_needs_regeneration)
        self.assertEqual(generate_user_embedding(self.user.pk, replacement), "generated")
        self.assertFalse(self.state().embedding_needs_regeneration)

    def test_eligibility_only_change_reuses_current_embedding(self):
        provider = FakeProvider()
        self.assertEqual(generate_user_embedding(self.user.pk, provider), "generated")
        profile = self.user.profile
        profile.weekly_available_hours = 4
        profile.save()
        self.assertFalse(self.state().embedding_needs_regeneration)
        self.assertEqual(generate_user_embedding(self.user.pk, provider), "skipped")
        self.assertEqual(provider.calls, 1)
        self.assertFalse(self.state().embedding_needs_regeneration)

    def test_failed_inference_preserves_invalidation_and_retry_succeeds(self):
        provider = FakeProvider()
        def fail():
            profile = self.user.profile
            profile.bio = "changed before failure"
            profile.save()
            raise RuntimeError("inference failed")

        before = OrganizationRecommendationState.objects.get(organization=self.organization).recommendation_revision
        provider.callback = fail
        with self.assertRaises(RuntimeError):
            generate_user_embedding(self.user.pk, provider)
        self.assertFalse(UserEmbedding.objects.filter(user=self.user).exists())
        self.assertTrue(self.state().embedding_needs_regeneration)
        self.assertGreater(OrganizationRecommendationState.objects.get(organization=self.organization).recommendation_revision, before)
        self.assertEqual(generate_user_embedding(self.user.pk, FakeProvider()), "generated")
        self.assertFalse(self.state().embedding_needs_regeneration)
