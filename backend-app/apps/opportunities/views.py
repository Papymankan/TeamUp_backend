from django.db import transaction
from django.db.models import BooleanField, Exists, F, OuterRef, Prefetch, Q, Value
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.applications.models import Application
from apps.notifications.services import create_notification
from apps.users.models import User
from apps.users.permissions import (
    IsGlobalAdminOrOrganizationSupport,
    IsMember,
)
from apps.users.organization_isolation import (
    filter_applications_for_recent,
    filter_opportunities_for_user,
)
from apps.users.serializers import ModerationReasonSerializer
from apps.users.pagination import PublicProfilePagination
from .models import Bookmark, Opportunity, OpportunityModerationAction
from .serializers import (
    BookmarkSerializer,
    OpportunityCreateSerializer,
    OpportunityDetailSerializer,
    HomePageSerializer,
    OpportunityFilterSerializer,
    OpportunityModerationHistorySerializer,
    OpportunitySerializer,
    OpportunityUpdateSerializer,
)


def annotate_bookmarked(queryset, user):
    if getattr(user, "is_authenticated", False) and getattr(
        user, "role", None
    ) == User.Role.MEMBER:
        return queryset.annotate(
            is_bookmarked=Exists(
                Bookmark.objects.filter(
                    user_id=user.pk,
                    opportunity_id=OuterRef("pk"),
                )
            )
        )
    return queryset.annotate(
        is_bookmarked=Value(False, output_field=BooleanField())
    )


def visible_opportunities_for_member(queryset, user):
    return queryset.filter(
        Q(
            moderation_status=Opportunity.ModerationStatus.NORMAL,
            status=Opportunity.Status.PUBLISHED,
        )
        | Q(owner_id=user.pk)
        | Q(
            moderation_status=Opportunity.ModerationStatus.NORMAL,
            status=Opportunity.Status.CLOSED,
            applications__applicant_id=user.pk,
        )
    ).distinct()


def parse_id_filter(value):
    if not value:
        return []
    values = value if isinstance(value, (list, tuple)) else [value]
    ids = []
    for group in values:
        for item in str(group).split(","):
            item = item.strip()
            if not item:
                raise serializers.ValidationError("شناسه‌ها باید اعداد صحیح باشند.")
            try:
                parsed = int(item)
            except (TypeError, ValueError) as error:
                raise serializers.ValidationError(
                    "شناسه‌ها باید اعداد صحیح باشند."
                ) from error
            if parsed < 1:
                raise serializers.ValidationError("شناسه‌ها باید اعداد مثبت باشند.")
            ids.append(parsed)
    return ids


OPPORTUNITY_FILTER_PARAMETERS = [
    OpenApiParameter("search", str, OpenApiParameter.QUERY, description="Search title or description."),
    OpenApiParameter("category", str, OpenApiParameter.QUERY, description="Portfolio category value."),
    OpenApiParameter("skills", str, OpenApiParameter.QUERY, description="Comma-separated skill IDs."),
    OpenApiParameter("interests", str, OpenApiParameter.QUERY, description="Comma-separated interest IDs."),
    OpenApiParameter("min_hours", float, OpenApiParameter.QUERY, description="Minimum weekly hours."),
    OpenApiParameter("max_hours", float, OpenApiParameter.QUERY, description="Maximum weekly hours."),
    OpenApiParameter("page", int, OpenApiParameter.QUERY),
    OpenApiParameter("page_size", int, OpenApiParameter.QUERY),
]


class OpportunityListCreateView(generics.ListCreateAPIView):
    pagination_class = PublicProfilePagination

    def get_permissions(self):
        if self.request.method == "POST":
            from apps.users.permissions import IsMember
            return [IsMember()]
        return [IsAuthenticated()]

    def get_serializer_class(self):
        if self.request.method == "POST":
            return OpportunityCreateSerializer
        return OpportunitySerializer

    def get_queryset(self):
        queryset = annotate_bookmarked(filter_opportunities_for_user(
            Opportunity.objects.all(),
            self.request.user,
        ), self.request.user).filter(
            status=Opportunity.Status.PUBLISHED,
            moderation_status=Opportunity.ModerationStatus.NORMAL,
        )
        filters = OpportunityFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        values = filters.validated_data

        search = values.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) | Q(description__icontains=search)
            )
        if "category" in values:
            queryset = queryset.filter(category=values["category"])

        skill_values = self.request.query_params.getlist("skills")
        if skill_values:
            skill_ids = parse_id_filter(skill_values)
            if skill_ids:
                queryset = queryset.filter(skills__id__in=skill_ids)

        interest_values = self.request.query_params.getlist("interests")
        if interest_values:
            interest_ids = parse_id_filter(interest_values)
            if interest_ids:
                queryset = queryset.filter(interests__id__in=interest_ids)

        if "min_hours" in values:
            queryset = queryset.filter(
                weekly_time_commitment_hours__gte=values["min_hours"]
            )
        if "max_hours" in values:
            queryset = queryset.filter(
                weekly_time_commitment_hours__lte=values["max_hours"]
            )
        if "status" in values:
            raise serializers.ValidationError(
                {"status": "وضعیت در فهرست عمومی قابل‌فیلتر نیست."}
            )

        return (
            queryset.select_related("owner")
            .prefetch_related("skills", "interests")
            .distinct()
            .order_by("-created_at")
        )

    @extend_schema(
        parameters=OPPORTUNITY_FILTER_PARAMETERS,
        responses={200: OpportunitySerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=OpportunityCreateSerializer,
        responses={201: OpportunitySerializer},
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.save()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        response = OpportunitySerializer(
            serializer.instance,
            context={"request": request},
        )
        return Response(response.data, status=status.HTTP_201_CREATED, headers=headers)


class RecentOpportunityListView(generics.ListAPIView):
    serializer_class = OpportunitySerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        return (
            annotate_bookmarked(filter_opportunities_for_user(
                Opportunity.objects.all(),
                self.request.user,
            ), self.request.user).filter(
                status=Opportunity.Status.PUBLISHED,
                moderation_status=Opportunity.ModerationStatus.NORMAL,
                skills__isnull=False,
                description__regex=r"\S",
            )
            .select_related("owner")
            .prefetch_related("skills", "interests")
            .distinct()
            .order_by(F("published_at").desc(nulls_last=True), "-created_at")[:9]
        )

    @extend_schema(responses={200: HomePageSerializer})
    def list(self, request, *args, **kwargs):
        opportunities = self.get_queryset()
        scoped_applications = filter_applications_for_recent(request.user)
        available_opportunities = filter_opportunities_for_user(
            Opportunity.objects.all(),
            request.user,
        ).filter(
            status=Opportunity.Status.PUBLISHED,
            moderation_status=Opportunity.ModerationStatus.NORMAL,
        )
        return Response(
            {
                "opportunities": OpportunitySerializer(
                    opportunities,
                    many=True,
                    context={"request": request},
                ).data,
                "metadata": {
                    "available_opportunities": available_opportunities.count(),
                    "accepted_applications": scoped_applications.filter(
                        status=Application.Status.ACCEPTED
                    ).count(),
                },
            }
        )


class OpportunityMineView(generics.ListAPIView):
    serializer_class = OpportunitySerializer
    permission_classes = [IsAuthenticated]
    pagination_class = PublicProfilePagination

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "status",
                str,
                OpenApiParameter.QUERY,
                description="draft, published, or closed.",
            ),
            OpenApiParameter("page", int, OpenApiParameter.QUERY),
            OpenApiParameter("page_size", int, OpenApiParameter.QUERY),
        ],
        responses={200: OpportunitySerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        queryset = filter_opportunities_for_user(
            Opportunity.objects.all(),
            self.request.user,
        )
        if getattr(self.request.user, "role", None) == User.Role.MEMBER:
            queryset = queryset.filter(owner=self.request.user)
        status_value = self.request.query_params.get("status")
        if status_value:
            if status_value not in Opportunity.Status.values:
                raise serializers.ValidationError(
                    {"status": "وضعیت باید draft، published یا closed باشد."}
                )
            queryset = queryset.filter(status=status_value)
        return (
            annotate_bookmarked(queryset, self.request.user).select_related("owner")
            .prefetch_related("skills", "interests")
            .order_by("-created_at")
        )


class OpportunityDetailView(generics.RetrieveUpdateDestroyAPIView):
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def get_queryset(self):
        return annotate_bookmarked(filter_opportunities_for_user(
            Opportunity.objects.select_related("owner").prefetch_related(
                "skills",
                "interests",
            ),
            self.request.user,
        ), self.request.user)

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsAuthenticated()]
        return [IsAuthenticated()]

    def get_serializer_class(self):
        if self.request.method == "PATCH":
            return OpportunityUpdateSerializer
        if self.request.method == "GET":
            return OpportunityDetailSerializer
        return OpportunitySerializer

    def get_object(self):
        opportunity = get_object_or_404(self.get_queryset(), pk=self.kwargs["pk"])
        role = getattr(self.request.user, "role", None)
        if self.request.method == "PATCH" or self.request.method == "DELETE":
            if (
                not getattr(self.request.user, "is_authenticated", False)
                or opportunity.owner_id != self.request.user.pk
            ):
                raise PermissionDenied("فقط صاحب فرصت می‌تواند آن را ویرایش یا حذف کند.")
            if (
                self.request.method == "PATCH"
                and opportunity.moderation_status
                == Opportunity.ModerationStatus.SUSPENDED
            ):
                raise serializers.ValidationError(
                    {"moderation_status": "فرصت تعلیق‌شده قابل ویرایش نیست."}
                )
            return opportunity
        if role == User.Role.GLOBAL_ADMIN:
            return opportunity
        if role == User.Role.ORGANIZATION_SUPPORT:
            return opportunity
        if opportunity.moderation_status == Opportunity.ModerationStatus.SUSPENDED:
            if opportunity.owner_id == self.request.user.pk:
                return opportunity
            raise Http404
        elif opportunity.status == Opportunity.Status.PUBLISHED:
            return opportunity
        elif (
            getattr(self.request.user, "is_authenticated", False)
            and opportunity.owner_id == self.request.user.pk
        ):
            return opportunity
        elif (
            opportunity.status == Opportunity.Status.CLOSED
            and getattr(self.request.user, "is_authenticated", False)
            and Application.objects.filter(
                opportunity=opportunity,
                applicant=self.request.user,
            ).exists()
        ):
            return opportunity
        raise Http404

    def destroy(self, request, *args, **kwargs):
        opportunity = self.get_object()
        if opportunity.moderation_status == Opportunity.ModerationStatus.SUSPENDED:
            return Response(
                {"detail": "فرصت تعلیق‌شده قابل حذف نیست."},
                status=status.HTTP_409_CONFLICT,
            )
        if opportunity.moderation_actions.exists():
            return Response(
                {"detail": "فرصتی دارای سابقه نظارت قابل حذف نیست."},
                status=status.HTTP_409_CONFLICT,
            )
        if opportunity.applications.exists():
            return Response(
                {
                    "detail": (
                        "این فرصت دارای درخواست‌های ارسال‌شده است و به‌منظور "
                        "حفظ داده‌ها قابل حذف نیست."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        opportunity = self.get_object()
        serializer = self.get_serializer(
            opportunity,
            data=request.data,
            partial=partial,
        )
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        response = OpportunitySerializer(
            serializer.instance,
            context={"request": request},
        )
        return Response(response.data)


class OpportunityBookmarkView(APIView):
    permission_classes = [IsMember]

    @extend_schema(
        request=None,
        responses={201: BookmarkSerializer, 200: BookmarkSerializer},
    )
    def post(self, request, pk):
        opportunity = get_object_or_404(
            visible_opportunities_for_member(
                filter_opportunities_for_user(
                    Opportunity.objects.all(),
                    request.user,
                ),
                request.user,
            ),
            pk=pk,
        )
        bookmark, created = Bookmark.objects.get_or_create(
            user=request.user,
            opportunity=opportunity,
        )
        bookmark.opportunity = annotate_bookmarked(
            Opportunity.objects.select_related("owner").prefetch_related(
                "skills",
                "interests",
            ),
            request.user,
        ).get(pk=opportunity.pk)
        response_status = (
            status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )
        return Response(
            BookmarkSerializer(
                bookmark,
                context={"request": request},
            ).data,
            status=response_status,
        )

    @extend_schema(request=None, responses={204: None})
    def delete(self, request, pk):
        Bookmark.objects.filter(
            user=request.user,
            opportunity_id=pk,
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class BookmarkListView(generics.ListAPIView):
    permission_classes = [IsMember]
    serializer_class = BookmarkSerializer
    pagination_class = PublicProfilePagination

    def get_queryset(self):
        user = self.request.user
        visible_opportunities = visible_opportunities_for_member(
            filter_opportunities_for_user(
                Opportunity.objects.all(),
                user,
            ),
            user,
        )
        opportunity_queryset = annotate_bookmarked(
            Opportunity.objects.select_related("owner").prefetch_related(
                "skills",
                "interests",
            ),
            user,
        )
        return (
            Bookmark.objects.filter(
                user=user,
                opportunity_id__in=visible_opportunities.values("pk"),
            )
            .prefetch_related(
                Prefetch(
                    "opportunity",
                    queryset=opportunity_queryset,
                )
            )
            .order_by("-created_at", "-pk")
        )


class OpportunityPublishView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = OpportunitySerializer

    @extend_schema(responses={200: OpportunitySerializer})
    def post(self, request, pk):
        opportunity = get_object_or_404(
            Opportunity.objects.select_related("owner").prefetch_related("skills", "interests"),
            pk=pk,
        )
        if opportunity.owner_id != request.user.pk:
            raise PermissionDenied("فقط صاحب فرصت می‌تواند آن را منتشر کند.")
        if opportunity.moderation_status == Opportunity.ModerationStatus.SUSPENDED:
            raise serializers.ValidationError(
                {"moderation_status": "فرصت تعلیق‌شده قابل انتشار مجدد نیست."}
            )
        if opportunity.status not in (
            Opportunity.Status.DRAFT,
            Opportunity.Status.CLOSED,
        ):
            return Response(
                {"detail": "فقط فرصت‌های پیش‌نویس یا بسته قابل انتشار هستند."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not opportunity.title.strip():
            return Response(
                {"title": "برای انتشار، عنوان فرصت الزامی است."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if opportunity.category not in PortfolioCategories():
            return Response(
                {"category": "دسته‌بندی فرصت معتبر نیست."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        opportunity.status = Opportunity.Status.PUBLISHED
        opportunity.published_at = now
        opportunity.closed_at = None
        opportunity.save(update_fields=["status", "published_at", "closed_at", "updated_at"])
        return Response(
            OpportunitySerializer(opportunity, context={"request": request}).data
        )


def PortfolioCategories():
    from apps.users.models import PortfolioItem

    return dict(PortfolioItem.ItemType.choices).keys()


class OpportunityCloseView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = OpportunitySerializer

    @extend_schema(responses={200: OpportunitySerializer})
    def post(self, request, pk):
        opportunity = get_object_or_404(
            Opportunity.objects.select_related("owner").prefetch_related("skills", "interests"),
            pk=pk,
        )
        if opportunity.owner_id != request.user.pk:
            raise PermissionDenied("فقط صاحب فرصت می‌تواند آن را ببندد.")
        if opportunity.moderation_status == Opportunity.ModerationStatus.SUSPENDED:
            raise serializers.ValidationError(
                {"moderation_status": "فرصت تعلیق‌شده است."}
            )
        if opportunity.status != Opportunity.Status.PUBLISHED:
            return Response(
                {"detail": "فقط فرصت‌های منتشرشده قابل بستن هستند."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        opportunity.status = Opportunity.Status.CLOSED
        opportunity.closed_at = timezone.now()
        opportunity.save(update_fields=["status", "closed_at", "updated_at"])
        return Response(
            OpportunitySerializer(opportunity, context={"request": request}).data
        )


class ModeratedOpportunityListView(generics.ListAPIView):
    serializer_class = OpportunitySerializer
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    pagination_class = PublicProfilePagination

    def get_queryset(self):
        queryset = annotate_bookmarked(filter_opportunities_for_user(
            Opportunity.objects.all(),
            self.request.user,
        ), self.request.user)
        return queryset.select_related("owner").prefetch_related(
            "skills",
            "interests",
        ).order_by("-created_at")


class ModeratedOpportunityDetailView(generics.RetrieveAPIView):
    serializer_class = OpportunitySerializer
    permission_classes = [IsGlobalAdminOrOrganizationSupport]

    def get_queryset(self):
        return annotate_bookmarked(filter_opportunities_for_user(
            Opportunity.objects.select_related("owner").prefetch_related(
                "skills",
                "interests",
            ),
            self.request.user,
        ), self.request.user)


class OpportunityModerationActionView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    action = None

    @extend_schema(
        request=ModerationReasonSerializer,
        responses=OpportunitySerializer,
    )
    def post(self, request, pk):
        with transaction.atomic():
            queryset = filter_opportunities_for_user(
                Opportunity.objects.select_for_update().select_related(
                    "owner",
                    "organization",
                ),
                request.user,
            )
            opportunity = get_object_or_404(queryset, pk=pk)
            serializer = ModerationReasonSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            reason = serializer.validated_data["reason"]

            if self.action == OpportunityModerationAction.Action.SUSPEND:
                if (
                    opportunity.moderation_status
                    == Opportunity.ModerationStatus.SUSPENDED
                ):
                    raise serializers.ValidationError(
                        {"moderation_status": "فرصت قبلاً تعلیق شده است."}
                    )
                opportunity.pre_moderation_status = opportunity.status
                opportunity.moderation_status = Opportunity.ModerationStatus.SUSPENDED
                opportunity.moderation_reason = reason
                opportunity.suspended_at = timezone.now()
                opportunity.save(
                    update_fields=[
                        "pre_moderation_status",
                        "moderation_status",
                        "moderation_reason",
                        "suspended_at",
                        "updated_at",
                    ]
                )
            elif self.action == OpportunityModerationAction.Action.RESTORE:
                if (
                    opportunity.moderation_status
                    != Opportunity.ModerationStatus.SUSPENDED
                ):
                    raise serializers.ValidationError(
                        {"moderation_status": "فرصت در حالت تعلیق نیست."}
                    )
                if opportunity.pre_moderation_status:
                    opportunity.status = opportunity.pre_moderation_status
                opportunity.pre_moderation_status = None
                opportunity.moderation_status = Opportunity.ModerationStatus.NORMAL
                opportunity.moderation_reason = ""
                opportunity.suspended_at = None
                opportunity.save(
                    update_fields=[
                        "status",
                        "pre_moderation_status",
                        "moderation_status",
                        "moderation_reason",
                        "suspended_at",
                        "updated_at",
                    ]
                )
            else:
                raise serializers.ValidationError("عملیات نامعتبر است.")

            audit = OpportunityModerationAction.objects.create(
                actor=request.user,
                target=opportunity,
                organization=opportunity.organization,
                action=self.action,
                reason=reason,
            )
            if self.action == OpportunityModerationAction.Action.SUSPEND:
                create_notification(
                    recipient=opportunity.owner,
                    title="فرصت شما تعلیق شد",
                    message=f'فرصت "{opportunity.title}" تعلیق شده است.',
                    event_type="opportunity_suspended",
                    action={
                        "type": "navigate",
                        "target_type": "opportunity",
                        "target_id": opportunity.pk,
                    },
                    dedupe_key=f"opportunity-suspended:{opportunity.pk}:{audit.pk}",
                )
            else:
                create_notification(
                    recipient=opportunity.owner,
                    title="فرصت شما بازیابی شد",
                    message=f'فرصت "{opportunity.title}" دوباره قابل مشاهده است.',
                    event_type="opportunity_restored",
                    action={
                        "type": "navigate",
                        "target_type": "opportunity",
                        "target_id": opportunity.pk,
                    },
                    dedupe_key=f"opportunity-restored:{opportunity.pk}:{audit.pk}",
                )

        return Response(
            OpportunitySerializer(
                opportunity,
                context={"request": request},
            ).data
        )


class OpportunitySuspendView(OpportunityModerationActionView):
    action = OpportunityModerationAction.Action.SUSPEND


class OpportunityRestoreView(OpportunityModerationActionView):
    action = OpportunityModerationAction.Action.RESTORE


class OpportunityModerationHistoryListView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]

    @extend_schema(
        responses=OpportunityModerationHistorySerializer(many=True),
    )
    def get(self, request):
        queryset = OpportunityModerationAction.objects.select_related(
            "actor",
            "target",
            "organization",
        )
        if request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=request.user.organization_id
            )
        return Response(
            [
                {
                    "id": item.pk,
                    "actor_id": item.actor_id,
                    "target_opportunity_id": item.target_id,
                    "organization_id": item.organization_id,
                    "action": item.action,
                    "reason": item.reason,
                    "created_at": item.created_at,
                }
                for item in queryset.order_by("-created_at")
            ]
        )
