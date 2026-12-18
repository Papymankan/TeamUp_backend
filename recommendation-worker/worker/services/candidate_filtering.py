from django.contrib.auth import get_user_model
from django.db.models import BooleanField, Case, Exists, F, OuterRef, Q, Value, When

from apps.applications.models import Application
from apps.opportunities.models import Opportunity
from apps.users.models import UserInterest, UserSkill


def get_eligible_candidate_pairs(organization_id, *, using="default", chunk_size=500):
    """Stream (user_id, opportunity_id) pairs for a new generation."""
    if organization_id is None:
        raise ValueError("organization_id is required")
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")

    user_model = get_user_model()
    opportunity_id = OuterRef("organization__opportunities__pk")
    shared_skills = UserSkill.objects.using(using).filter(
        user_id=OuterRef("pk"), skill__opportunities__pk=opportunity_id
    )
    shared_interests = UserInterest.objects.using(using).filter(
        user_id=OuterRef("pk"), interest__opportunities__pk=opportunity_id
    )
    blocking_applications = Application.objects.using(using).filter(
        applicant_id=OuterRef("pk"), opportunity_id=opportunity_id
    ).exclude(status=Application.Status.WITHDRAWN)

    pairs = (
        user_model.objects.using(using)
        .filter(
            organization_id=organization_id,
            organization__is_active=True,
            role=user_model.Role.MEMBER,
            is_active=True,
            email_verified=True,
            approval_status=user_model.ApprovalStatus.APPROVED,
            moderation_status=user_model.ModerationStatus.ACTIVE,
            organization__opportunities__status=Opportunity.Status.PUBLISHED,
            organization__opportunities__moderation_status=Opportunity.ModerationStatus.NORMAL,
            organization__opportunities__owner__organization_id=F(
                "organization__opportunities__organization_id"
            ),
            organization__opportunities__owner__role=user_model.Role.MEMBER,
            organization__opportunities__owner__is_active=True,
            organization__opportunities__owner__email_verified=True,
            organization__opportunities__owner__approval_status=user_model.ApprovalStatus.APPROVED,
            organization__opportunities__owner__moderation_status=user_model.ModerationStatus.ACTIVE,
            profile__isnull=False,
        )
        .alias(
            candidate_owner=F("organization__opportunities__owner_id"),
            availability_matches=Case(
                When(profile__weekly_available_hours__isnull=True, then=Value(True)),
                When(
                    profile__weekly_available_hours__gte=F(
                        "organization__opportunities__weekly_time_commitment_hours"
                    ),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            ),
            shared_skill=Exists(shared_skills),
            shared_interest=Exists(shared_interests),
            blocking_application=Exists(blocking_applications),
        )
        .filter(
            Q(shared_skill=True) | Q(shared_interest=True),
            availability_matches=True,
            blocking_application=False,
        )
        .exclude(candidate_owner=F("pk"))
        .order_by("pk", "organization__opportunities__pk")
        .values_list("pk", "organization__opportunities__pk")
    )
    return pairs.iterator(chunk_size=chunk_size)
