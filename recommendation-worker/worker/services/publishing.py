import math
from collections import defaultdict
from contextlib import closing

from django.db import transaction
from django.utils import timezone

from apps.recommendations.models import OrganizationRecommendationState, Recommendation, RecommendationGeneration
from apps.users.models import Organization


class PublicationError(Exception):
    pass


def validate_generation(generation, expected_count, using="default"):
    rows = Recommendation.objects.using(using).filter(generation=generation).values_list(
        "user_id", "opportunity_id", "similarity_score", "user_rank", "opportunity_rank",
        "user__organization_id", "opportunity__organization_id",
    ).iterator(chunk_size=500)
    pairs, user_ranks, opportunity_ranks = set(), defaultdict(set), defaultdict(set)
    count = 0
    with closing(rows):
        for user_id, opportunity_id, score, user_rank, opportunity_rank, user_org, opportunity_org in rows:
            count += 1
            pair = (user_id, opportunity_id)
            if pair in pairs or user_org != generation.organization_id or opportunity_org != generation.organization_id:
                raise PublicationError("Duplicate or cross-organization recommendation")
            pairs.add(pair)
            if not math.isfinite(score) or not -1 <= score <= 1:
                raise PublicationError("Invalid similarity score")
            if user_rank is None and opportunity_rank is None:
                raise PublicationError("Recommendation has no rank")
            for rank, ranks, entity in ((user_rank, user_ranks, user_id), (opportunity_rank, opportunity_ranks, opportunity_id)):
                if rank is not None:
                    if rank < 1 or rank > 30 or rank in ranks[entity]:
                        raise PublicationError("Invalid or duplicate recommendation rank")
                    ranks[entity].add(rank)
    if count != expected_count:
        raise PublicationError("Stored recommendation count does not match calculation")
    if any(ranks != set(range(1, len(ranks) + 1)) for groups in (user_ranks, opportunity_ranks) for ranks in groups.values()):
        raise PublicationError("Recommendation ranks are not contiguous")


def activate_generation(organization_id, generation_id, captured_revision, expected_count, using="default"):
    with transaction.atomic(using=using):
        organization = (
            Organization.objects.using(using)
            .select_for_update()
            .get(pk=organization_id)
        )
        if not organization.is_active:
            raise PublicationError("Organization is inactive")
        state = OrganizationRecommendationState.objects.using(using).select_for_update().get(organization_id=organization_id)
        generation = RecommendationGeneration.objects.using(using).select_for_update().get(pk=generation_id)
        if generation.organization_id != organization_id or generation.status != RecommendationGeneration.Status.BUILDING:
            raise PublicationError("Generation is no longer eligible for activation")
        if state.recommendation_revision != captured_revision or state.processed_revision > captured_revision:
            raise PublicationError("Organization changed during calculation; retry")
        active = list(RecommendationGeneration.objects.using(using).filter(organization_id=organization_id, status=RecommendationGeneration.Status.ACTIVE).values_list("pk", flat=True))
        if active != ([state.active_generation_id] if state.active_generation_id is not None else []):
            raise PublicationError("Active generation and organization pointer disagree")
        validate_generation(generation, expected_count, using)
        if active:
            RecommendationGeneration.objects.using(using).filter(pk=active[0]).update(status=RecommendationGeneration.Status.SUPERSEDED)
        generation.status = RecommendationGeneration.Status.ACTIVE
        generation.completed_at = timezone.now()
        generation.save(using=using, update_fields=["status", "completed_at"])
        state.active_generation = generation
        state.processed_revision = captured_revision
        state.save(using=using, update_fields=["active_generation", "processed_revision"])


def cleanup_superseded_generations(organization_id, using="default", retain=1):
    if retain < 1:
        raise ValueError("At least one superseded generation must be retained")
    with transaction.atomic(using=using):
        state = OrganizationRecommendationState.objects.using(using).select_for_update().get(organization_id=organization_id)
        ids = list(RecommendationGeneration.objects.using(using).filter(organization_id=organization_id, status=RecommendationGeneration.Status.SUPERSEDED).exclude(pk=state.active_generation_id).order_by("-completed_at", "-pk").values_list("pk", flat=True))
        deleted, _ = RecommendationGeneration.objects.using(using).filter(pk__in=ids[retain:], status=RecommendationGeneration.Status.SUPERSEDED).delete()
        return deleted
