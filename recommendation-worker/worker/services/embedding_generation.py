from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.opportunities.models import Opportunity
from apps.recommendations.models import OpportunityEmbedding, OpportunityRecommendationState, UserEmbedding, UserRecommendationState
from apps.recommendations.services.change_tracking import mark_organization_recommendations_dirty
from .embedding_provider import validate_vector
from .semantic_text import opportunity_text, source_hash, user_text


class RecommendationStateMissing(RuntimeError):
    pass


def _fingerprint(embedding):
    if embedding is None:
        return None
    return (embedding.pk, embedding.generated_at, embedding.model_name, embedding.model_version, embedding.source_hash)


def _current(embedding, provider, digest):
    if embedding is None or (embedding.model_name, embedding.model_version, embedding.source_hash) != (provider.model_name, provider.model_version, digest):
        return False
    try:
        validate_vector(embedding.embedding)
    except ValueError:
        return False
    return True


def _generate(entity_id, provider, entity_model, state_model, embedding_model, relation, builder, using):
    lookup = {f"{relation}_id": entity_id}
    with transaction.atomic(using=using):
        try:
            state = state_model.objects.using(using).select_for_update().get(**lookup)
        except state_model.DoesNotExist as exc:
            raise RecommendationStateMissing(
                f"{relation.capitalize()} recommendation state is missing; "
                "run the state preflight while source writes are quiesced"
            ) from exc
        entities = entity_model.objects.using(using)
        entity = (entities.only("pk", "organization_id") if relation == "user" else entities).get(pk=entity_id)
        revision = state.source_revision
        embedding = embedding_model.objects.using(using).filter(**lookup).first()
        baseline = _fingerprint(embedding)
        state.embedding_needs_regeneration = True
        state.save(update_fields=["embedding_needs_regeneration"])
        mark_organization_recommendations_dirty(entity.organization_id, using)

    text = builder(entity)
    digest = source_hash(text)
    if not _current(embedding, provider, digest):
        vector = validate_vector(provider.embed(text))
    else:
        vector = None

    with transaction.atomic(using=using):
        state = state_model.objects.using(using).select_for_update().get(**lookup)
        entities = entity_model.objects.using(using)
        entity = (entities.only("pk", "organization_id") if relation == "user" else entities).get(pk=entity_id)
        if state.source_revision != revision or source_hash(builder(entity)) != digest:
            return "stale"
        current = embedding_model.objects.using(using).filter(**lookup).first()
        if _current(current, provider, digest):
            state.embedding_needs_regeneration = False
            state.save(update_fields=["embedding_needs_regeneration"])
            mark_organization_recommendations_dirty(entity.organization_id, using)
            return "skipped"
        if _fingerprint(current) != baseline:
            return "stale"
        if vector is None:
            return "stale"
        embedding_model.objects.using(using).update_or_create(
            **lookup,
            defaults={"embedding": vector, "model_name": provider.model_name, "model_version": provider.model_version, "source_hash": digest, "generated_at": timezone.now()},
        )
        state.embedding_needs_regeneration = False
        state.save(update_fields=["embedding_needs_regeneration"])
        mark_organization_recommendations_dirty(entity.organization_id, using)
        return "generated"


def generate_user_embedding(user_id, provider, using="default"):
    return _generate(user_id, provider, get_user_model(), UserRecommendationState, UserEmbedding, "user", user_text, using)


def generate_opportunity_embedding(opportunity_id, provider, using="default"):
    return _generate(opportunity_id, provider, Opportunity, OpportunityRecommendationState, OpportunityEmbedding, "opportunity", opportunity_text, using)
