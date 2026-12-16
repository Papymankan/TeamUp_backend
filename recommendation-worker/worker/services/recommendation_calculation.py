import re
from collections import Counter
from dataclasses import dataclass
from itertools import islice

from django.db.models import Prefetch

from apps.recommendations.models import OpportunityEmbedding, UserEmbedding
from apps.users.models import UserInterest, UserSkill
from .candidate_filtering import get_eligible_candidate_pairs
from .ranking import rank_recommendations
from .semantic_text import TEXT_VERSION, opportunity_text, source_hash, user_text
from .similarity import normalize_vector, normalized_similarity


@dataclass(frozen=True)
class CalculationResult:
    recommendations: list
    examined_pairs: int
    scored_pairs: int
    skipped_pairs_by_reason: dict


def _validate_identity(model_name, model_version):
    if not isinstance(model_name, str) or not model_name.strip() or not isinstance(model_version, str):
        raise ValueError("A model name and version are required")
    parts = model_version.split(":")
    if len(parts) != 3 or not re.fullmatch(r"[0-9a-f]{40}", parts[0]) or parts[1] != TEXT_VERSION or not parts[2]:
        raise ValueError("Model version must specify an immutable revision, current text version and configuration")


def _prepare(embedding, relation, model_name, model_version):
    if embedding is None:
        return None, f"missing_{relation}_embedding"
    entity = getattr(embedding, relation)
    state = getattr(entity, "recommendation_state", None)
    if state is None or state.embedding_needs_regeneration:
        return None, f"stale_{relation}_embedding"
    if (embedding.model_name, embedding.model_version) != (model_name, model_version):
        return None, f"incompatible_{relation}_embedding"
    try:
        text = user_text(entity) if relation == "user" else opportunity_text(entity)
        if source_hash(text) != embedding.source_hash:
            return None, f"stale_{relation}_embedding"
        return normalize_vector(embedding.embedding), None
    except ValueError:
        return None, f"invalid_{relation}_embedding"


def _batch_embeddings(pairs, using):
    user_ids = {user_id for user_id, _ in pairs}
    opportunity_ids = {opportunity_id for _, opportunity_id in pairs}
    users = UserEmbedding.objects.using(using).filter(user_id__in=user_ids).defer("user__password").select_related(
        "user__profile__major", "user__recommendation_state"
    ).prefetch_related(
        "user__profile__portfolio_items",
        Prefetch("user__user_skills", queryset=UserSkill.objects.using(using).select_related("skill")),
        Prefetch("user__user_interests", queryset=UserInterest.objects.using(using).select_related("interest")),
    )
    opportunities = OpportunityEmbedding.objects.using(using).filter(opportunity_id__in=opportunity_ids).select_related(
        "opportunity__recommendation_state"
    ).prefetch_related("opportunity__skills", "opportunity__interests")
    return ({embedding.user_id: embedding for embedding in users},
            {embedding.opportunity_id: embedding for embedding in opportunities})


def calculate_organization_recommendations(organization_id, *, model_name, model_version, using="default", batch_size=500):
    _validate_identity(model_name, model_version)
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    candidates = iter(get_eligible_candidate_pairs(organization_id, using=using, chunk_size=batch_size))
    skipped = Counter()
    counts = [0, 0]

    def scores():
        while pairs := list(islice(candidates, batch_size)):
            user_embeddings, opportunity_embeddings = _batch_embeddings(pairs, using)
            users = {user_id: _prepare(user_embeddings.get(user_id), "user", model_name, model_version) for user_id in {pair[0] for pair in pairs}}
            opportunities = {opportunity_id: _prepare(opportunity_embeddings.get(opportunity_id), "opportunity", model_name, model_version) for opportunity_id in {pair[1] for pair in pairs}}
            for user_id, opportunity_id in pairs:
                counts[0] += 1
                user_vector, user_error = users[user_id]
                opportunity_vector, opportunity_error = opportunities[opportunity_id]
                if user_error or opportunity_error:
                    skipped[user_error or opportunity_error] += 1
                    continue
                score = normalized_similarity(user_vector, opportunity_vector)
                counts[1] += 1
                yield user_id, opportunity_id, score

    recommendations = rank_recommendations(scores())
    return CalculationResult(recommendations, counts[0], counts[1], dict(skipped))
