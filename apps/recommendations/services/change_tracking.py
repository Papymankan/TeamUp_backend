"""Persist invalidations; each detected event increments affected revisions once."""

from django.db import transaction
from django.db.models import F

from apps.recommendations.models import (
    OpportunityRecommendationState,
    OrganizationRecommendationState,
    UserRecommendationState,
)


def mark_organization_recommendations_dirty(organization_id, using="default"):
    if organization_id is None:
        return
    states = OrganizationRecommendationState.objects.using(using)
    states.get_or_create(organization_id=organization_id)
    states.filter(organization_id=organization_id).update(
        recommendation_revision=F("recommendation_revision") + 1
    )


def _mark_entity(model, field, entity_id, semantic, using):
    states = model.objects.using(using)
    lookup = {field: entity_id}
    with transaction.atomic(using=using):
        states.get_or_create(**lookup)
        changes = {
            "recommendations_need_recalculation": True,
            "source_revision": F("source_revision") + 1,
        }
        if semantic:
            changes["embedding_needs_regeneration"] = True
        states.filter(**lookup).update(**changes)


def mark_user_dirty(user_id, semantic=False, using="default"):
    _mark_entity(UserRecommendationState, "user_id", user_id, semantic, using)


def mark_opportunity_dirty(opportunity_id, semantic=False, using="default"):
    _mark_entity(OpportunityRecommendationState, "opportunity_id", opportunity_id, semantic, using)


def capture_organization_revision(organization_id, using="default"):
    state, _ = OrganizationRecommendationState.objects.using(using).get_or_create(
        organization_id=organization_id
    )
    return state.recommendation_revision


def mark_revision_processed(organization_id, revision, using="default"):
    with transaction.atomic(using=using):
        state = OrganizationRecommendationState.objects.using(using).select_for_update().get(
            organization_id=organization_id
        )
        if revision < 0 or revision > state.recommendation_revision:
            raise ValueError("Captured revision is outside the recorded revision range.")
        if revision < state.processed_revision:
            raise ValueError("Captured revision has already been superseded.")
        if revision > state.processed_revision:
            state.processed_revision = revision
            state.save(update_fields=["processed_revision"], using=using)
