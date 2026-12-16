import math
from collections import Counter
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.opportunities.models import Opportunity
from apps.recommendations.models import (
    OpportunityEmbedding, OpportunityRecommendationState, OrganizationRecommendationState,
    Recommendation, RecommendationGeneration, UserEmbedding, UserRecommendationState,
)
from worker.services.ranking import rank_recommendations
from worker.services.recommendation_calculation import calculate_organization_recommendations
from worker.services.semantic_text import opportunity_text, source_hash, user_text
from worker.services.similarity import cosine_similarity
from apps.users.models import Organization, Skill, User, UserSkill


MODEL = "Qwen/Qwen3-Embedding-0.6B"
VERSION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3:text-v1:normalized"
VECTOR = [1.0] + [0.0] * 1023


class SimilarityTests(SimpleTestCase):
    def test_cosine_values(self):
        orthogonal = [0.0, 1.0] + [0.0] * 1022
        self.assertAlmostEqual(cosine_similarity(VECTOR, VECTOR), 1.0)
        self.assertAlmostEqual(cosine_similarity(VECTOR, orthogonal), 0.0)
        self.assertAlmostEqual(cosine_similarity(VECTOR, [-value for value in VECTOR]), -1.0)
        self.assertLessEqual(abs(cosine_similarity([0.1] * 1024, [0.1] * 1024)), 1.0)

    def test_invalid_vectors(self):
        for vector in ([1.0], [0.0] * 1024, [math.nan] * 1024, [math.inf] * 1024):
            with self.subTest(vector=vector[:2]), self.assertRaises(ValueError):
                cosine_similarity(VECTOR, vector)


class RankingTests(SimpleTestCase):
    def test_independent_top_thirty_and_union(self):
        pairs = [(1, opportunity_id, 1.0) for opportunity_id in range(1, 32)]
        pairs += [(user_id, 1, 1.0) for user_id in range(2, 33)]
        result = rank_recommendations(iter(reversed(pairs)))
        by_pair = {(row.user_id, row.opportunity_id): row for row in result}
        self.assertEqual((by_pair[(1, 1)].user_rank, by_pair[(1, 1)].opportunity_rank), (1, 1))
        self.assertEqual((by_pair[(1, 31)].user_rank, by_pair[(1, 31)].opportunity_rank), (None, 1))
        self.assertEqual((by_pair[(32, 1)].user_rank, by_pair[(32, 1)].opportunity_rank), (1, None))
        self.assertEqual(by_pair[(1, 30)].user_rank, 30)
        self.assertEqual(by_pair[(30, 1)].opportunity_rank, 30)
        self.assertEqual(len(result), 62)
        for field, group in (("user_rank", "user_id"), ("opportunity_rank", "opportunity_id")):
            counts = Counter(getattr(row, group) for row in result if getattr(row, field) is not None)
            self.assertTrue(all(count <= 30 for count in counts.values()))
            for entity_id in counts:
                ranks = [getattr(row, field) for row in result if getattr(row, group) == entity_id and getattr(row, field) is not None]
                self.assertEqual(sorted(ranks), list(range(1, len(ranks) + 1)))
        self.assertEqual(result, rank_recommendations(pairs))

    def test_empty_and_single_pair(self):
        self.assertEqual(rank_recommendations([]), [])
        row = rank_recommendations([(5, 7, -0.5)])[0]
        self.assertEqual((row.user_rank, row.opportunity_rank, row.similarity_score), (1, 1, -0.5))

    def test_scores_rank_independently(self):
        rows = {(row.user_id, row.opportunity_id): row for row in rank_recommendations([(1, 1, .4), (1, 2, .8), (2, 1, .9)])}
        self.assertEqual((rows[1, 1].user_rank, rows[1, 1].opportunity_rank), (2, 2))
        self.assertEqual(rows[1, 2].user_rank, 1)
        self.assertEqual(rows[2, 1].opportunity_rank, 1)


class CalculationTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Calculation", slug="calculation")
        self.user = User.objects.create_user(email="calculation@example.com", organization=self.organization)
        self.owner = User.objects.create_user(email="calculation-owner@example.com", organization=self.organization)
        self.user.profile.weekly_available_hours = 5
        self.user.profile.save()
        self.opportunity = Opportunity.objects.create(owner=self.owner, organization=self.organization, title="Test", category="project", weekly_time_commitment_hours=1, status=Opportunity.Status.PUBLISHED)
        self.skill = Skill.objects.create(name="Calculation skill")
        UserSkill.objects.create(user=self.user, skill=self.skill)
        self.opportunity.skills.add(self.skill)
        self.set_embeddings()

    def set_embeddings(self):
        UserEmbedding.objects.update_or_create(user=self.user, defaults=dict(embedding=VECTOR, model_name=MODEL, model_version=VERSION, source_hash=source_hash(user_text(self.user)), generated_at=timezone.now()))
        OpportunityEmbedding.objects.update_or_create(opportunity=self.opportunity, defaults=dict(embedding=VECTOR, model_name=MODEL, model_version=VERSION, source_hash=source_hash(opportunity_text(self.opportunity)), generated_at=timezone.now()))
        UserRecommendationState.objects.filter(user=self.user).update(embedding_needs_regeneration=False)
        OpportunityRecommendationState.objects.filter(opportunity=self.opportunity).update(embedding_needs_regeneration=False)

    def calculate(self, **kwargs):
        return calculate_organization_recommendations(self.organization.pk, model_name=MODEL, model_version=VERSION, **kwargs)

    def test_integration_read_only(self):
        states = [list(model.objects.values_list()) for model in (UserRecommendationState, OpportunityRecommendationState, OrganizationRecommendationState)]
        with CaptureQueriesContext(connection) as queries:
            result = self.calculate()
        self.assertEqual((result.examined_pairs, result.scored_pairs, result.skipped_pairs_by_reason), (1, 1, {}))
        self.assertEqual((result.recommendations[0].user_id, result.recommendations[0].opportunity_id), (self.user.pk, self.opportunity.pk))
        self.assertTrue(all(query["sql"].lstrip().upper().startswith(("SELECT", "DECLARE")) for query in queries))
        self.assertFalse(any('"users_user"."password"' in query["sql"] for query in queries))
        self.assertEqual(states, [list(model.objects.values_list()) for model in (UserRecommendationState, OpportunityRecommendationState, OrganizationRecommendationState)])
        self.assertFalse(Recommendation.objects.exists())
        self.assertFalse(RecommendationGeneration.objects.exists())

    def test_missing_embeddings_and_dirty_states(self):
        UserEmbedding.objects.filter(user=self.user).delete()
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"missing_user_embedding": 1})
        self.set_embeddings()
        OpportunityEmbedding.objects.filter(opportunity=self.opportunity).delete()
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"missing_opportunity_embedding": 1})
        self.set_embeddings()
        UserRecommendationState.objects.filter(user=self.user).update(embedding_needs_regeneration=True)
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"stale_user_embedding": 1})
        self.set_embeddings()
        OpportunityRecommendationState.objects.filter(opportunity=self.opportunity).update(embedding_needs_regeneration=True)
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"stale_opportunity_embedding": 1})

    def test_incompatible_identity_and_stale_hash(self):
        for field, value in (("model_name", "another"), ("model_version", "a" * 40 + ":text-v1:normalized"), ("model_version", "a" * 40 + ":text-v2:normalized")):
            with self.subTest(field=field, value=value):
                UserEmbedding.objects.filter(user=self.user).update(**{field: value})
                self.assertEqual(self.calculate().skipped_pairs_by_reason, {"incompatible_user_embedding": 1})
                self.set_embeddings()
        OpportunityEmbedding.objects.filter(opportunity=self.opportunity).update(source_hash="old")
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"stale_opportunity_embedding": 1})
        self.set_embeddings()
        OpportunityEmbedding.objects.filter(opportunity=self.opportunity).update(model_name="another")
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"incompatible_opportunity_embedding": 1})
        self.set_embeddings()
        UserEmbedding.objects.filter(user=self.user).update(source_hash="old")
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"stale_user_embedding": 1})
        with self.assertRaises(ValueError):
            calculate_organization_recommendations(self.organization.pk, model_name=MODEL, model_version="a" * 40 + ":text-v2:normalized")

    def test_zero_vector_is_skipped(self):
        UserEmbedding.objects.filter(user=self.user).update(embedding=[0.0] * 1024)
        self.assertEqual(self.calculate().skipped_pairs_by_reason, {"invalid_user_embedding": 1})

    def test_batched_queries_and_organization_isolation(self):
        other = Organization.objects.create(name="Other calculation", slug="other-calculation")
        User.objects.create_user(email="foreign-calculation@example.com", organization=other)
        with CaptureQueriesContext(connection) as single:
            self.calculate()
        pairs = [(self.user.pk, self.opportunity.pk)] * 20
        with patch("worker.services.recommendation_calculation.get_eligible_candidate_pairs", return_value=iter(pairs)):
            with CaptureQueriesContext(connection) as repeated:
                self.calculate(batch_size=100)
        self.assertEqual(len(single), len(repeated) + 1)
        result = calculate_organization_recommendations(other.pk, model_name=MODEL, model_version=VERSION)
        self.assertEqual(result.examined_pairs, 0)
        self.assertFalse(result.recommendations)
