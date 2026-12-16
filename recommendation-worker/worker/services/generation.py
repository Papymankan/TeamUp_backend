from dataclasses import dataclass
from itertools import islice

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.opportunities.models import Opportunity
from apps.recommendations.models import (
    OpportunityRecommendationState, OrganizationRecommendationState, Recommendation,
    RecommendationGeneration, UserRecommendationState,
)
from apps.users.models import Organization
from .publishing import PublicationError, activate_generation
from .recommendation_calculation import _validate_identity, calculate_organization_recommendations


class GenerationError(Exception):
    pass


@dataclass(frozen=True)
class GenerationResult:
    status: str
    generation_id: int
    recommendation_count: int


def bootstrap_organization(organization_id, using="default", batch_size=500):
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    with transaction.atomic(using=using):
        organization = (
            Organization.objects.using(using)
            .select_for_update()
            .get(pk=organization_id)
        )
        if not organization.is_active:
            raise GenerationError("Organization is inactive")
        OrganizationRecommendationState.objects.using(using).get_or_create(organization_id=organization_id)
        changed = False
        for entity_model, state_model, field in (
            (get_user_model(), UserRecommendationState, "user_id"),
            (Opportunity, OpportunityRecommendationState, "opportunity_id"),
        ):
            entities = entity_model.objects.using(using).filter(organization_id=organization_id)
            missing = iter(entities.filter(recommendation_state__isnull=True).values_list("pk", flat=True).iterator(chunk_size=batch_size))
            while ids := list(islice(missing, batch_size)):
                state_model.objects.using(using).bulk_create([state_model(**{field: entity_id}) for entity_id in ids], ignore_conflicts=True, batch_size=batch_size)
                changed = True
            updated = state_model.objects.using(using).filter(**{f"{field[:-3]}__organization_id": organization_id, f"{field[:-3]}__embedding__isnull": True}, embedding_needs_regeneration=False).update(embedding_needs_regeneration=True, recommendations_need_recalculation=True, source_revision=F("source_revision") + 1)
            changed = changed or bool(updated)
        if changed:
            OrganizationRecommendationState.objects.using(using).filter(organization_id=organization_id).update(recommendation_revision=F("recommendation_revision") + 1)


def _start(organization_id, model_name, model_version, force, using):
    with transaction.atomic(using=using):
        organization = (
            Organization.objects.using(using)
            .select_for_update()
            .get(pk=organization_id)
        )
        if not organization.is_active:
            raise GenerationError("Organization is inactive")
        state = OrganizationRecommendationState.objects.using(using).select_for_update().get(organization_id=organization_id)
        generations = RecommendationGeneration.objects.using(using).filter(organization_id=organization_id)
        if generations.filter(status=RecommendationGeneration.Status.BUILDING).exists():
            raise GenerationError("A build already exists; recover it explicitly only after verifying the worker stopped")
        active = list(generations.filter(status=RecommendationGeneration.Status.ACTIVE))
        if [generation.pk for generation in active] != ([state.active_generation_id] if state.active_generation_id is not None else []):
            raise GenerationError("Active generation and organization pointer disagree")
        if active and not force and state.recommendation_revision == state.processed_revision and (active[0].model_name, active[0].model_version) == (model_name, model_version):
            return None, state.recommendation_revision, active[0]
        generation = generations.create(organization_id=organization_id, model_name=model_name, model_version=model_version, status=RecommendationGeneration.Status.BUILDING)
        return generation, state.recommendation_revision, None


def _persist(generation, recommendations, using, batch_size):
    with transaction.atomic(using=using):
        current = RecommendationGeneration.objects.using(using).select_for_update().get(pk=generation.pk)
        if current.status != RecommendationGeneration.Status.BUILDING:
            raise GenerationError("Build was cancelled or recovered")
        rows = iter(recommendations)
        while batch := list(islice(rows, batch_size)):
            Recommendation.objects.using(using).bulk_create([
                Recommendation(generation_id=generation.pk, user_id=row.user_id, opportunity_id=row.opportunity_id,
                               similarity_score=row.similarity_score, user_rank=row.user_rank, opportunity_rank=row.opportunity_rank)
                for row in batch
            ], batch_size=batch_size)


def generate_recommendations(organization_id, *, model_name, model_version, force=False, using="default", batch_size=500):
    _validate_identity(model_name, model_version)
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    bootstrap_organization(organization_id, using=using, batch_size=batch_size)
    generation, revision, active = _start(organization_id, model_name, model_version, force, using)
    if active is not None:
        return GenerationResult("unchanged", active.pk, active.recommendations.count())
    try:
        result = calculate_organization_recommendations(organization_id, model_name=model_name, model_version=model_version, using=using, batch_size=batch_size)
        if result.skipped_pairs_by_reason or result.examined_pairs != result.scored_pairs:
            raise GenerationError("Incomplete calculation; refresh missing, stale, incompatible or invalid embeddings and retry: " + str(result.skipped_pairs_by_reason))
        if len(result.recommendations) > result.scored_pairs or bool(result.scored_pairs) != bool(result.recommendations):
            raise GenerationError("Calculation returned inconsistent recommendation counts")
        _persist(generation, result.recommendations, using, batch_size)
        activate_generation(organization_id, generation.pk, revision, len(result.recommendations), using)
        return GenerationResult("active", generation.pk, len(result.recommendations))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (GenerationError, PublicationError)) else f"Generation failed ({type(exc).__name__})"
        RecommendationGeneration.objects.using(using).filter(pk=generation.pk, status=RecommendationGeneration.Status.BUILDING).update(status=RecommendationGeneration.Status.FAILED, completed_at=timezone.now(), error_message=reason[:1000])
        raise GenerationError(reason) from exc


def recover_building_generation(organization_id, generation_id, using="default"):
    with transaction.atomic(using=using):
        OrganizationRecommendationState.objects.using(using).select_for_update().get(organization_id=organization_id)
        generation = RecommendationGeneration.objects.using(using).select_for_update().get(pk=generation_id, organization_id=organization_id)
        if generation.status != RecommendationGeneration.Status.BUILDING:
            raise GenerationError("Generation is not building")
        generation.status = RecommendationGeneration.Status.FAILED
        generation.completed_at = timezone.now()
        generation.error_message = "Build recovered manually after worker interruption"
        generation.save(using=using, update_fields=["status", "completed_at", "error_message"])
