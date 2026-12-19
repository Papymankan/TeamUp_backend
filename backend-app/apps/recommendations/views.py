from django.http import Http404
from django.db.models import OuterRef, Subquery
from django.shortcuts import get_object_or_404
from rest_framework import generics
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from drf_spectacular.utils import extend_schema

from apps.opportunities.models import Opportunity
from apps.applications.models import Application
from apps.invitations.models import Invitation
from apps.recommendations.models import Recommendation, RecommendationGeneration
from apps.recommendations.serializers import (
    OpportunityUserRecommendationSerializer,
    UserOpportunityRecommendationSerializer,
)
from apps.recommendations.services.retrieval import (
    RecommendationContext,
    get_recommendation_context,
)
from apps.users.models import User
from apps.users.eligibility import is_eligible_member
from apps.users.organization_isolation import filter_opportunities_for_user


class RecommendationPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 30


class RecommendationListAPIView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    pagination_class = RecommendationPagination

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        context = getattr(
            self,
            "recommendation_context",
            RecommendationContext(False, None, True, None),
        )
        response.data["freshness"] = {
            "is_stale": context.is_stale,
            "generated_at": context.generated_at,
        }
        return response


class MyRecommendedOpportunitiesView(RecommendationListAPIView):
    serializer_class = UserOpportunityRecommendationSerializer

    @extend_schema(responses={200: UserOpportunityRecommendationSerializer(many=True)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        if user.role != User.Role.MEMBER:
            raise PermissionDenied("Recommendation access is limited to members.")
        if (
            not user.is_active
            or not user.email_verified
            or user.approval_status != User.ApprovalStatus.APPROVED
            or user.moderation_status != User.ModerationStatus.ACTIVE
            or user.organization_id is None
        ):
            raise PermissionDenied("Recommendation access is limited to eligible members.")

        context = get_recommendation_context(user.organization_id)
        self.recommendation_context = context
        if not context.organization_active or context.generation_id is None:
            return Recommendation.objects.none()

        return (
            Recommendation.objects.filter(
                generation_id=context.generation_id,
                generation__status=RecommendationGeneration.Status.ACTIVE,
                generation__organization_id=user.organization_id,
                user_id=user.pk,
                user__organization_id=user.organization_id,
                user__role=User.Role.MEMBER,
                user__is_active=True,
                user__email_verified=True,
                user__approval_status=User.ApprovalStatus.APPROVED,
                user__moderation_status=User.ModerationStatus.ACTIVE,
                user__organization__is_active=True,
                opportunity__organization_id=user.organization_id,
                opportunity__organization__is_active=True,
                opportunity__status=Opportunity.Status.PUBLISHED,
                opportunity__moderation_status=Opportunity.ModerationStatus.NORMAL,
                opportunity__owner__organization_id=user.organization_id,
                opportunity__owner__role=User.Role.MEMBER,
                opportunity__owner__is_active=True,
                opportunity__owner__email_verified=True,
                opportunity__owner__approval_status=User.ApprovalStatus.APPROVED,
                opportunity__owner__moderation_status=User.ModerationStatus.ACTIVE,
                user_rank__isnull=False,
                user_rank__gte=1,
                user_rank__lte=30,
            )
            .select_related("opportunity", "opportunity__owner")
            .prefetch_related("opportunity__skills", "opportunity__interests")
            .order_by("user_rank", "opportunity_id")
        )


class RecommendedUsersForOpportunityView(RecommendationListAPIView):
    serializer_class = OpportunityUserRecommendationSerializer

    @extend_schema(responses={200: OpportunityUserRecommendationSerializer(many=True)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        requester = self.request.user
        if requester.role not in (User.Role.MEMBER, User.Role.GLOBAL_ADMIN):
            raise PermissionDenied(
                "Only the opportunity owner or a Global Admin can view recommended users."
            )

        opportunities = filter_opportunities_for_user(
            Opportunity.objects.select_related("organization", "owner"),
            requester,
        )
        opportunity = get_object_or_404(opportunities, pk=self.kwargs["pk"])
        if (
            requester.role == User.Role.MEMBER
            and opportunity.owner_id != requester.pk
        ):
            raise PermissionDenied(
                "Only the opportunity owner can view recommended users."
            )

        context = get_recommendation_context(opportunity.organization_id)
        self.recommendation_context = context
        if not context.organization_active or context.generation_id is None:
            return Recommendation.objects.none()

        if (
            opportunity.status != Opportunity.Status.PUBLISHED
            or opportunity.moderation_status != Opportunity.ModerationStatus.NORMAL
            or not self._is_eligible_owner(opportunity)
        ):
            raise Http404

        invitations = Invitation.objects.filter(
            opportunity_id=OuterRef("opportunity_id"), invitee_id=OuterRef("user_id")
        ).order_by("-created_at", "-pk")
        applications = Application.objects.filter(
            opportunity_id=OuterRef("opportunity_id"), applicant_id=OuterRef("user_id")
        ).order_by("-applied_at", "-pk")
        return (
            Recommendation.objects.filter(
                generation_id=context.generation_id,
                generation__status=RecommendationGeneration.Status.ACTIVE,
                generation__organization_id=opportunity.organization_id,
                opportunity_id=opportunity.pk,
                opportunity__organization_id=opportunity.organization_id,
                opportunity__organization__is_active=True,
                opportunity__status=Opportunity.Status.PUBLISHED,
                opportunity__moderation_status=Opportunity.ModerationStatus.NORMAL,
                opportunity__owner__organization_id=opportunity.organization_id,
                opportunity__owner__role=User.Role.MEMBER,
                opportunity__owner__is_active=True,
                opportunity__owner__email_verified=True,
                opportunity__owner__approval_status=User.ApprovalStatus.APPROVED,
                opportunity__owner__moderation_status=User.ModerationStatus.ACTIVE,
                user__organization_id=opportunity.organization_id,
                user__organization__is_active=True,
                user__role=User.Role.MEMBER,
                user__is_active=True,
                user__email_verified=True,
                user__approval_status=User.ApprovalStatus.APPROVED,
                user__moderation_status=User.ModerationStatus.ACTIVE,
                user__profile__isnull=False,
                opportunity_rank__isnull=False,
                opportunity_rank__gte=1,
                opportunity_rank__lte=30,
            )
            .annotate(
                relationship_invitation_id=Subquery(invitations.values("pk")[:1]),
                relationship_invitation_status=Subquery(invitations.values("status")[:1]),
                relationship_application_id=Subquery(applications.values("pk")[:1]),
                relationship_application_status=Subquery(applications.values("status")[:1]),
            )
            .select_related("user", "user__profile", "user__profile__major")
            .prefetch_related("user__user_skills__skill", "user__user_interests__interest")
            .order_by("opportunity_rank", "user_id")
        )

    @staticmethod
    def _is_eligible_owner(opportunity):
        return is_eligible_member(
            opportunity.owner,
            opportunity.organization_id,
        )
