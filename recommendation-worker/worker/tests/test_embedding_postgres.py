from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import skipUnless

from django.db import close_old_connections, connection
from django.test import TransactionTestCase

from apps.recommendations.models import OrganizationRecommendationState, UserEmbedding, UserRecommendationState
from worker.services.embedding_generation import generate_user_embedding
from worker.tests.test_embeddings import FakeProvider
from apps.users.models import Organization, User


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class EmbeddingPostgresConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Embedding concurrency", slug="embedding-concurrency")
        self.user = User.objects.create_user(email="concurrency@example.com", organization=self.organization)

    def run_paused(self, action, provider=None):
        entered = Event()
        release = Event()
        provider = provider or FakeProvider()

        def pause():
            entered.set()
            if not release.wait(15):
                raise TimeoutError("Provider was not released")

        provider.callback = pause

        def worker():
            close_old_connections()
            try:
                return generate_user_embedding(self.user.pk, provider)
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
