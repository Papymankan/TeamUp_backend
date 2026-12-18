from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase

from apps.applications.models import Application
from apps.opportunities.models import Opportunity
from apps.users.models import Organization, User
from worker.commands.bootstrap_states import Command as BootstrapStatesCommand
from worker.commands.generate_recommendations import Command as RecommendationsCommand

from apps.recommendations.models import (
    OpportunityRecommendationState,
    OrganizationRecommendationState,
    Recommendation,
    RecommendationGeneration,
    UserRecommendationState,
)
from apps.recommendations.services.change_tracking import mark_organization_recommendations_dirty
from worker.services.embedding_generation import generate_user_embedding
from worker.services.generation import (
    GenerationError,
    bootstrap_organization,
    bootstrap_unaffiliated_user_states,
    generate_recommendations,
    recover_building_generation,
)
from worker.services.publishing import (
    PublicationError,
    activate_generation,
    cleanup_superseded_generations,
)
from worker.services.ranking import RankedRecommendation
from worker.services.recommendation_calculation import CalculationResult
from worker.tests.test_calculation import CalculationTests, MODEL, VERSION
from worker.tests.test_embeddings import FakeProvider


class GenerationTests(TestCase):
    setUp = CalculationTests.setUp
    set_embeddings = CalculationTests.set_embeddings

    def generate(self, **kwargs):
        return generate_recommendations(self.organization.pk, model_name=MODEL, model_version=VERSION, **kwargs)

    def state(self):
        return OrganizationRecommendationState.objects.get(organization=self.organization)

    def test_first_generation_persists_ranks_and_clean_skip_force(self):
        first = self.generate()
        row = Recommendation.objects.get(generation_id=first.generation_id)
        self.assertEqual((row.user_id, row.opportunity_id, row.user_rank, row.opportunity_rank), (self.user.pk, self.opportunity.pk, 1, 1))
        self.assertEqual((self.state().active_generation_id, self.state().processed_revision), (first.generation_id, self.state().recommendation_revision))
        self.assertEqual(self.generate().status, "unchanged")
        second = self.generate(force=True)
        self.assertNotEqual(first.generation_id, second.generation_id)
        self.assertEqual(RecommendationGeneration.objects.get(pk=first.generation_id).status, "superseded")
        self.assertEqual((RecommendationGeneration.objects.get(pk=second.generation_id).model_name, RecommendationGeneration.objects.get(pk=second.generation_id).model_version), (MODEL, VERSION))

    def test_empty_generation(self):
        self.opportunity.skills.clear()
        result = self.generate()
        self.assertEqual((result.status, result.recommendation_count), ("active", 0))
        self.assertEqual(self.state().active_generation_id, result.generation_id)

    def test_inactive_organization_cannot_start_generation(self):
        organization = Organization.objects.create(
            name="Inactive generation",
            slug="inactive-generation",
            is_active=False,
        )

        with self.assertRaisesRegex(GenerationError, "inactive"):
            generate_recommendations(
                organization.pk,
                model_name=MODEL,
                model_version=VERSION,
            )

        self.assertTrue(
            OrganizationRecommendationState.objects.filter(
                organization=organization
            ).exists()
        )
        self.assertFalse(
            RecommendationGeneration.objects.filter(
                organization=organization
            ).exists()
        )

    def test_nullable_rank_is_preserved(self):
        result = CalculationResult([RankedRecommendation(self.user.pk, self.opportunity.pk, .5, 1, None)], 1, 1, {})
        with patch("worker.services.generation.calculate_organization_recommendations", return_value=result):
            generation = self.generate()
        row = Recommendation.objects.get(generation_id=generation.generation_id)
        self.assertEqual((row.user_rank, row.opportunity_rank), (1, None))

    def test_failures_preserve_active_and_processed_revision(self):
        first = self.generate()
        before = self.state().processed_revision
        mark_organization_recommendations_dirty(self.organization.pk)
        for result in (
            CalculationResult([], 1, 0, {"missing_user_embedding": 1}),
            CalculationResult([], 1, 0, {"stale_user_embedding": 1}),
            CalculationResult([], 1, 0, {"incompatible_user_embedding": 1}),
            CalculationResult([RankedRecommendation(self.user.pk, self.opportunity.pk, float("nan"), 1, 1)], 1, 1, {}),
            CalculationResult([RankedRecommendation(self.user.pk, self.opportunity.pk, .5, 2, 1)], 1, 1, {}),
        ):
            with self.subTest(result=result), patch("worker.services.generation.calculate_organization_recommendations", return_value=result):
                with self.assertRaises(GenerationError):
                    self.generate()
                self.assertEqual((self.state().active_generation_id, self.state().processed_revision), (first.generation_id, before))
                self.assertEqual(RecommendationGeneration.objects.get(pk=first.generation_id).status, "active")
                self.assertGreater(self.state().recommendation_revision, before)

    def test_insert_validation_and_activation_failure(self):
        first = self.generate()
        for target in ("_persist", "activate_generation"):
            with self.subTest(target=target), patch("worker.services.generation." + target, side_effect=RuntimeError("secret")):
                with self.assertRaisesRegex(GenerationError, "RuntimeError"):
                    self.generate(force=True)
                self.assertEqual(self.state().active_generation_id, first.generation_id)
                self.assertNotIn("secret", RecommendationGeneration.objects.filter(status="failed").latest("pk").error_message)

    def test_activation_rolls_back_after_superseding_previous(self):
        first = self.generate()
        original_save = RecommendationGeneration.save
        def fail_activation(instance, *args, **kwargs):
            if instance.status == RecommendationGeneration.Status.ACTIVE:
                raise RuntimeError("activation failure")
            return original_save(instance, *args, **kwargs)
        with patch.object(RecommendationGeneration, "save", fail_activation):
            with self.assertRaises(GenerationError):
                self.generate(force=True)
        self.assertEqual(self.state().active_generation_id, first.generation_id)
        self.assertEqual(RecommendationGeneration.objects.get(pk=first.generation_id).status, "active")

    def test_revision_change_prevents_activation(self):
        first = self.generate()
        old_processed = self.state().processed_revision
        def changed(*args, **kwargs):
            mark_organization_recommendations_dirty(self.organization.pk)
            return CalculationResult([], 0, 0, {})
        with patch("worker.services.generation.calculate_organization_recommendations", side_effect=changed):
            with self.assertRaisesRegex(GenerationError, "changed"):
                self.generate(force=True)
        self.assertEqual((self.state().active_generation_id, self.state().processed_revision), (first.generation_id, old_processed))
        self.assertGreater(self.state().recommendation_revision, old_processed)

    def test_deactivation_during_calculation_preserves_previous_active_generation(self):
        first = self.generate()

        def deactivate_organization(*args, **kwargs):
            organization = Organization.objects.get(pk=self.organization.pk)
            organization.is_active = False
            organization.save(update_fields=("is_active", "updated_at"))
            return CalculationResult([], 0, 0, {})

        with patch(
            "worker.services.generation.calculate_organization_recommendations",
            side_effect=deactivate_organization,
        ):
            with self.assertRaisesRegex(GenerationError, "inactive"):
                self.generate(force=True)

        self.assertEqual(self.state().active_generation_id, first.generation_id)
        self.assertEqual(
            RecommendationGeneration.objects.get(pk=first.generation_id).status,
            RecommendationGeneration.Status.ACTIVE,
        )
        self.assertEqual(
            RecommendationGeneration.objects.filter(
                organization=self.organization,
                status=RecommendationGeneration.Status.FAILED,
            ).count(),
            1,
        )

    def test_bootstrap_missing_state_and_embedding_is_idempotent(self):
        UserRecommendationState.objects.filter(user=self.user).delete()
        before = self.state().recommendation_revision
        bootstrap_organization(
            self.organization.pk,
            source_writes_quiesced=True,
        )
        self.assertTrue(UserRecommendationState.objects.get(user=self.user).embedding_needs_regeneration)
        self.assertGreater(self.state().recommendation_revision, before)
        after = self.state().recommendation_revision
        bootstrap_organization(
            self.organization.pk,
            source_writes_quiesced=True,
        )
        self.assertEqual(self.state().recommendation_revision, after)
        self.assertTrue(hasattr(self.user, "embedding"))

    def test_bootstrap_requires_explicit_quiescence_confirmation(self):
        with self.assertRaisesRegex(GenerationError, "quiesced"):
            bootstrap_organization(self.organization.pk)

    def test_preflight_initializes_unaffiliated_user_states(self):
        user = User.objects.create_user(
            email="global-admin-state@example.com",
            role=User.Role.GLOBAL_ADMIN,
        )
        UserRecommendationState.objects.filter(user=user).delete()

        initialized = bootstrap_unaffiliated_user_states(
            source_writes_quiesced=True,
        )

        self.assertEqual(initialized, 1)
        self.assertTrue(UserRecommendationState.objects.filter(user=user).exists())

    def test_generation_refuses_missing_entity_state(self):
        UserRecommendationState.objects.filter(user=self.user).delete()

        with self.assertRaisesRegex(GenerationError, "preflight"):
            self.generate()

        self.assertFalse(
            UserRecommendationState.objects.filter(user=self.user).exists()
        )

    def test_bootstrap_command_requires_quiescence_confirmation(self):
        with self.assertRaisesRegex(CommandError, "quiesced"):
            call_command(BootstrapStatesCommand(), stdout=StringIO())

    def test_building_and_explicit_recovery(self):
        bootstrap_organization(
            self.organization.pk,
            source_writes_quiesced=True,
        )
        generation = RecommendationGeneration.objects.create(organization=self.organization, model_name=MODEL, model_version=VERSION)
        with self.assertRaisesRegex(GenerationError, "already exists"):
            self.generate()
        recover_building_generation(self.organization.pk, generation.pk)
        generation.refresh_from_db()
        self.assertEqual(generation.status, "failed")
        self.assertEqual(self.generate().status, "active")

    def test_cleanup_keeps_active_and_previous(self):
        first = self.generate()
        second = self.generate(force=True)
        third = self.generate(force=True)
        cleanup_superseded_generations(self.organization.pk)
        self.assertFalse(RecommendationGeneration.objects.filter(pk=first.generation_id).exists())
        self.assertTrue(RecommendationGeneration.objects.filter(pk__in=[second.generation_id, third.generation_id]).count() == 2)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertTrue(UserRecommendationState.objects.filter(user=self.user).exists())

    def test_cross_organization_record_rejected(self):
        other = Organization.objects.create(name="External", slug="external-generation")
        outsider = User.objects.create_user(email="external-generation@example.com", organization=other)
        result = CalculationResult([RankedRecommendation(outsider.pk, self.opportunity.pk, .5, 1, 1)], 1, 1, {})
        with patch("worker.services.generation.calculate_organization_recommendations", return_value=result):
            with self.assertRaises(GenerationError):
                self.generate()
        self.assertIsNone(self.state().active_generation_id)

    def test_command(self):
        with self.assertRaises((CommandError, SystemExit)):
            call_command(RecommendationsCommand())
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_MODEL_REVISION": VERSION.split(":")[0]}):
            with self.assertRaises(CommandError):
                call_command(RecommendationsCommand(), 999999, stdout=StringIO())
            output = StringIO()
            call_command(RecommendationsCommand(), self.organization.pk, stdout=output)
            self.assertIn("status=active", output.getvalue())
            with patch("worker.services.generation.calculate_organization_recommendations", side_effect=RuntimeError("secret")):
                with self.assertRaises(CommandError):
                    call_command(RecommendationsCommand(), self.organization.pk, force=True, stdout=StringIO())


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class GenerationConcurrencyTests(TransactionTestCase):
    def test_simultaneous_build_and_revision_change(self):
        organization = Organization.objects.create(name="Concurrent generation", slug="concurrent-generation")
        entered, release = Event(), Event()
        def calculate(*args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise RuntimeError("timeout")
            return CalculationResult([], 0, 0, {})
        def worker():
            close_old_connections()
            try:
                return generate_recommendations(organization.pk, model_name=MODEL, model_version=VERSION)
            finally:
                close_old_connections()
        with patch("worker.services.generation.calculate_organization_recommendations", side_effect=calculate):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(worker)
                try:
                    self.assertTrue(entered.wait(15))
                    with self.assertRaisesRegex(GenerationError, "already exists"):
                        generate_recommendations(organization.pk, model_name=MODEL, model_version=VERSION)
                    mark_organization_recommendations_dirty(organization.pk)
                finally:
                    release.set()
                with self.assertRaisesRegex(GenerationError, "changed"):
                    future.result(timeout=15)
        state = OrganizationRecommendationState.objects.get(organization=organization)
        self.assertIsNone(state.active_generation_id)
        self.assertGreater(state.recommendation_revision, state.processed_revision)
        self.assertEqual(RecommendationGeneration.objects.filter(organization=organization, status="active").count(), 0)

    def test_source_change_after_revision_capture_prevents_activation(self):
        organization = Organization.objects.create(
            name="Source revision during build",
            slug="source-revision-during-build",
        )
        user = User.objects.create_user(
            email="revision-change@example.com",
            organization=organization,
        )
        opportunity = Opportunity.objects.create(
            owner=user,
            organization=organization,
            title="Revision test",
            category="project",
            weekly_time_commitment_hours=2,
        )
        entered, release = Event(), Event()

        def paused_calculation(*args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise RuntimeError("timeout")
            return CalculationResult([], 0, 0, {})

        def worker():
            close_old_connections()
            try:
                return generate_recommendations(
                    organization.pk,
                    model_name=MODEL,
                    model_version=VERSION,
                )
            finally:
                close_old_connections()

        with patch(
            "worker.services.generation.calculate_organization_recommendations",
            side_effect=paused_calculation,
        ):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(worker)
                try:
                    self.assertTrue(entered.wait(15))
                    Application.objects.create(
                        opportunity=opportunity,
                        applicant=user,
                    )
                finally:
                    release.set()
                with self.assertRaisesRegex(GenerationError, "changed"):
                    future.result(timeout=15)

        state = OrganizationRecommendationState.objects.get(organization=organization)
        self.assertIsNone(state.active_generation_id)
        self.assertGreater(state.recommendation_revision, state.processed_revision)

    def test_organization_deactivation_during_calculation_prevents_publication(self):
        organization = Organization.objects.create(
            name="Deactivate during build",
            slug="deactivate-during-build",
        )
        first = generate_recommendations(
            organization.pk,
            model_name=MODEL,
            model_version=VERSION,
        )
        entered, release = Event(), Event()

        def paused_calculation(*args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise RuntimeError("timeout")
            return CalculationResult([], 0, 0, {})

        def worker():
            close_old_connections()
            try:
                return generate_recommendations(
                    organization.pk,
                    model_name=MODEL,
                    model_version=VERSION,
                    force=True,
                )
            finally:
                close_old_connections()

        with patch(
            "worker.services.generation.calculate_organization_recommendations",
            side_effect=paused_calculation,
        ):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(worker)
                try:
                    self.assertTrue(entered.wait(15))
                    organization.is_active = False
                    organization.save(update_fields=("is_active", "updated_at"))
                finally:
                    release.set()
                with self.assertRaisesRegex(GenerationError, "inactive"):
                    future.result(timeout=15)

        state = OrganizationRecommendationState.objects.get(
            organization=organization
        )
        self.assertEqual(state.active_generation_id, first.generation_id)
        self.assertEqual(
            RecommendationGeneration.objects.get(pk=first.generation_id).status,
            RecommendationGeneration.Status.ACTIVE,
        )
        self.assertEqual(
            RecommendationGeneration.objects.filter(
                organization=organization,
                status=RecommendationGeneration.Status.ACTIVE,
            ).count(),
            1,
        )

    def test_deactivation_at_publication_boundary_prevents_activation(self):
        organization = Organization.objects.create(
            name="Deactivate at publication",
            slug="deactivate-at-publication",
        )
        first = generate_recommendations(
            organization.pk,
            model_name=MODEL,
            model_version=VERSION,
        )
        entered, release = Event(), Event()
        original_activate = activate_generation

        def paused_activate(*args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise RuntimeError("timeout")
            return original_activate(*args, **kwargs)

        def worker():
            close_old_connections()
            try:
                return generate_recommendations(
                    organization.pk,
                    model_name=MODEL,
                    model_version=VERSION,
                    force=True,
                )
            finally:
                close_old_connections()

        with patch(
            "worker.services.generation.calculate_organization_recommendations",
            return_value=CalculationResult([], 0, 0, {}),
        ), patch("worker.services.generation.activate_generation", side_effect=paused_activate):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(worker)
                try:
                    self.assertTrue(entered.wait(15))
                    organization.is_active = False
                    organization.save(update_fields=("is_active", "updated_at"))
                finally:
                    release.set()
                with self.assertRaisesRegex(GenerationError, "inactive"):
                    future.result(timeout=15)

        state = OrganizationRecommendationState.objects.get(organization=organization)
        self.assertEqual(state.active_generation_id, first.generation_id)
        self.assertEqual(
            RecommendationGeneration.objects.get(pk=first.generation_id).status,
            RecommendationGeneration.Status.ACTIVE,
        )

    def test_recovered_old_worker_cannot_overwrite_new_build(self):
        organization = Organization.objects.create(name="Recovered generation", slug="recovered-generation")
        entered, release = Event(), Event()
        def paused(*args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise RuntimeError("timeout")
            return CalculationResult([], 0, 0, {})
        def worker():
            close_old_connections()
            try:
                with patch("worker.services.generation.calculate_organization_recommendations", side_effect=paused):
                    return generate_recommendations(organization.pk, model_name=MODEL, model_version=VERSION)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(worker)
            try:
                self.assertTrue(entered.wait(15))
                old = RecommendationGeneration.objects.get(organization=organization, status="building")
                recover_building_generation(organization.pk, old.pk)
                with patch("worker.services.generation.calculate_organization_recommendations", return_value=CalculationResult([], 0, 0, {})):
                    new = generate_recommendations(organization.pk, model_name=MODEL, model_version=VERSION)
            finally:
                release.set()
            with self.assertRaises(GenerationError):
                future.result(timeout=15)
        self.assertEqual(OrganizationRecommendationState.objects.get(organization=organization).active_generation_id, new.generation_id)
        self.assertEqual(RecommendationGeneration.objects.get(pk=old.pk).status, "failed")

    def test_embedding_refresh_during_calculation_invalidates_build(self):
        organization = Organization.objects.create(name="Embedding refresh", slug="generation-embedding-refresh")
        user = User.objects.create_user(email="generation-refresh@example.com", organization=organization)
        entered, release = Event(), Event()
        def paused(*args, **kwargs):
            entered.set()
            if not release.wait(15):
                raise RuntimeError("timeout")
            return CalculationResult([], 0, 0, {})
        def worker():
            close_old_connections()
            try:
                return generate_recommendations(organization.pk, model_name=MODEL, model_version=VERSION)
            finally:
                close_old_connections()
        with patch("worker.services.generation.calculate_organization_recommendations", side_effect=paused):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(worker)
                try:
                    self.assertTrue(entered.wait(15))
                    self.assertEqual(generate_user_embedding(user.pk, FakeProvider()), "generated")
                finally:
                    release.set()
                with self.assertRaisesRegex(GenerationError, "changed"):
                    future.result(timeout=15)
        self.assertIsNone(OrganizationRecommendationState.objects.get(organization=organization).active_generation_id)

    def test_concurrent_worker_state_initialization_is_unique(self):
        organization = Organization.objects.create(
            name="Concurrent state initialization",
            slug="concurrent-state-initialization",
        )
        user = User.objects.create_user(
            email="state-init@example.com",
            organization=organization,
        )
        opportunity = Opportunity.objects.create(
            owner=user,
            organization=organization,
            title="State initialization",
            category="project",
            weekly_time_commitment_hours=2,
        )
        UserRecommendationState.objects.filter(user=user).delete()
        OpportunityRecommendationState.objects.filter(opportunity=opportunity).delete()
        OrganizationRecommendationState.objects.filter(organization=organization).delete()
        barrier = Barrier(2)

        def initialize():
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                bootstrap_organization(
                    organization.pk,
                    source_writes_quiesced=True,
                )
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(initialize) for _ in range(2)]
            for future in futures:
                future.result(timeout=30)

        self.assertTrue(
            OrganizationRecommendationState.objects.filter(
                organization=organization
            ).exists()
        )
        self.assertTrue(
            UserRecommendationState.objects.filter(user=user).exists()
        )
        self.assertTrue(
            OpportunityRecommendationState.objects.filter(
                opportunity=opportunity
            ).exists()
        )

    def test_publication_failure_preserves_older_active_generation(self):
        organization = Organization.objects.create(
            name="Publication failure",
            slug="publication-failure",
        )
        first = generate_recommendations(
            organization.pk,
            model_name=MODEL,
            model_version=VERSION,
        )

        with patch(
            "worker.services.generation.calculate_organization_recommendations",
            return_value=CalculationResult([], 0, 0, {}),
        ), patch(
            "worker.services.publishing.validate_generation",
            side_effect=PublicationError("deliberate test failure"),
        ):
            with self.assertRaisesRegex(GenerationError, "deliberate test failure"):
                generate_recommendations(
                    organization.pk,
                    model_name=MODEL,
                    model_version=VERSION,
                    force=True,
                )

        state = OrganizationRecommendationState.objects.get(organization=organization)
        self.assertEqual(state.active_generation_id, first.generation_id)
        self.assertEqual(
            RecommendationGeneration.objects.get(pk=first.generation_id).status,
            RecommendationGeneration.Status.ACTIVE,
        )
        self.assertEqual(
            RecommendationGeneration.objects.filter(
                organization=organization,
                status=RecommendationGeneration.Status.FAILED,
            ).count(),
            1,
        )
