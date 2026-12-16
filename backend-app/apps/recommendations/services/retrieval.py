import logging
from dataclasses import dataclass
from datetime import datetime

from rest_framework.exceptions import APIException

from apps.recommendations.models import (
    OrganizationRecommendationState,
    RecommendationGeneration,
)
from apps.users.models import Organization


logger = logging.getLogger(__name__)


class RecommendationDataInconsistent(APIException):
    status_code = 500
    default_detail = "Recommendation data is temporarily unavailable."
    default_code = "recommendation_data_inconsistent"


@dataclass(frozen=True)
class RecommendationContext:
    organization_active: bool
    generation_id: int | None
    is_stale: bool
    generated_at: datetime | None


def get_recommendation_context(organization_id):
    state = (
        OrganizationRecommendationState.objects.select_related(
            "organization",
            "active_generation",
        )
        .filter(organization_id=organization_id)
        .first()
    )
    if state is None:
        organization = Organization.objects.filter(pk=organization_id).only(
            "is_active"
        ).first()
        if organization is None:
            logger.error(
                "Recommendation organization is missing organization_id=%s",
                organization_id,
            )
            raise RecommendationDataInconsistent()
        return RecommendationContext(
            organization_active=organization.is_active,
            generation_id=None,
            is_stale=True,
            generated_at=None,
        )

    is_stale = state.recommendation_revision != state.processed_revision
    if not state.organization.is_active:
        return RecommendationContext(
            organization_active=False,
            generation_id=None,
            is_stale=is_stale,
            generated_at=None,
        )

    generation = state.active_generation
    if generation is None:
        return RecommendationContext(
            organization_active=True,
            generation_id=None,
            is_stale=is_stale,
            generated_at=None,
        )

    if (
        generation.status != RecommendationGeneration.Status.ACTIVE
        or generation.organization_id != organization_id
        or generation.completed_at is None
    ):
        logger.error(
            "Recommendation generation pointer is inconsistent "
            "organization_id=%s generation_id=%s status=%s",
            organization_id,
            generation.pk,
            generation.status,
        )
        raise RecommendationDataInconsistent()

    return RecommendationContext(
        organization_active=True,
        generation_id=generation.pk,
        is_stale=is_stale,
        generated_at=generation.completed_at,
    )
