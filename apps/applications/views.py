from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.opportunities.models import Opportunity
from apps.users.models import User
from apps.users.organization_isolation import (
    filter_applications_for_user,
    filter_opportunities_for_user,
)
from apps.users.permissions import IsMember
from apps.users.pagination import PublicProfilePagination
from apps.notifications.services import create_notification
from .email_utils import send_application_status_email
from .models import Application
from .serializers import (
    ApplicationCreateSerializer,
    MyApplicationSerializer,
    OpportunityApplicantListSerializer,
    OpportunityApplicationSerializer,
)


class ApplyToOpportunityView(APIView):
    permission_classes = [IsMember]
    serializer_class = ApplicationCreateSerializer

    @extend_schema(
        request=ApplicationCreateSerializer,
        responses={201: MyApplicationSerializer},
    )
    def post(self, request, pk):
        serializer = ApplicationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                opportunity = get_object_or_404(
                    filter_opportunities_for_user(
                        Opportunity.objects.select_for_update(),
                        request.user,
                    ),
                    pk=pk,
                )
                if (
                    opportunity.moderation_status
                    == Opportunity.ModerationStatus.SUSPENDED
                ):
                    raise serializers.ValidationError(
                        {"opportunity": "این فرصت تعلیق‌شده است."}
                    )
                if opportunity.status != Opportunity.Status.PUBLISHED:
                    raise serializers.ValidationError(
                        {"opportunity": "فقط فرصت‌های منتشرشده درخواست می‌پذیرند."}
                    )
                if opportunity.owner_id == request.user.pk:
                    raise serializers.ValidationError(
                        {
                            "opportunity": (
                                "نمی‌توانید برای فرصت خودتان درخواست ارسال کنید."
                            )
                        }
                    )
                active_application = Application.objects.filter(
                    opportunity=opportunity,
                    applicant=request.user,
                ).exclude(status=Application.Status.WITHDRAWN)
                if active_application.exists():
                    raise serializers.ValidationError(
                        {"detail": "برای این فرصت قبلاً درخواست ارسال کرده‌اید."}
                    )
                application = Application.objects.create(
                    opportunity=opportunity,
                    applicant=request.user,
                    message=serializer.validated_data.get("message"),
                )
                create_notification(
                    recipient=opportunity.owner,
                    title="درخواست جدید دریافت شد",
                    message=f'درخواست جدیدی برای فرصت "{opportunity.title}" ارسال شد.',
                    event_type="application_submitted",
                    action={
                        "type": "navigate",
                        "target_type": "opportunity",
                        "target_id": opportunity.pk,
                        "section": "applications",
                    },
                    dedupe_key=f"application-submitted:{application.pk}",
                )
        except IntegrityError as error:
            if Application.objects.filter(
                opportunity=opportunity,
                applicant=request.user,
            ).exclude(status=Application.Status.WITHDRAWN).exists():
                raise serializers.ValidationError(
                    {"detail": "برای این فرصت قبلاً درخواست ارسال کرده‌اید."}
                ) from error
            raise

        return Response(
            MyApplicationSerializer(
                application,
                context={"request": request},
            ).data,
            status=status.HTTP_201_CREATED,
        )


class MyApplicationListView(generics.ListAPIView):
    serializer_class = MyApplicationSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = PublicProfilePagination

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "status",
                str,
                OpenApiParameter.QUERY,
                description="pending, accepted, rejected, or withdrawn.",
            ),
            OpenApiParameter("page", int, OpenApiParameter.QUERY),
            OpenApiParameter("page_size", int, OpenApiParameter.QUERY),
        ],
        responses={200: MyApplicationSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        role = getattr(self.request.user, "role", None)
        if role == User.Role.MEMBER:
            queryset = Application.objects.filter(applicant=self.request.user)
        else:
            queryset = filter_applications_for_user(
                Application.objects.all(),
                self.request.user,
            )
        queryset = queryset.select_related("opportunity")
        status_value = self.request.query_params.get("status")
        if status_value:
            if status_value not in Application.Status.values:
                raise serializers.ValidationError(
                    {"status": "وضعیت درخواست معتبر نیست."}
                )
            queryset = queryset.filter(status=status_value)
        return queryset.order_by("-applied_at")


class OpportunityApplicantListView(generics.ListAPIView):
    serializer_class = OpportunityApplicationSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = PublicProfilePagination

    @extend_schema(
        parameters=[
            OpenApiParameter("page", int, OpenApiParameter.QUERY),
            OpenApiParameter("page_size", int, OpenApiParameter.QUERY),
        ],
        responses={200: OpportunityApplicantListSerializer},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        self.opportunity = get_object_or_404(
            filter_opportunities_for_user(
                Opportunity.objects.only(
                    "id",
                    "title",
                    "status",
                    "owner_id",
                    "organization_id",
                ),
                self.request.user,
            ),
            pk=self.kwargs["pk"],
        )
        role = getattr(self.request.user, "role", None)
        if (
            role == User.Role.MEMBER
            and self.opportunity.owner_id != self.request.user.pk
        ):
            raise PermissionDenied("فقط صاحب فرصت می‌تواند درخواست‌های آن را ببیند.")
        return (
            Application.objects.filter(opportunity=self.opportunity)
            .select_related("applicant")
            .order_by("-applied_at")
        )

    def get_paginated_response(self, data):
        response = super().get_paginated_response(data)
        response.data["opportunity"] = {
            "id": self.opportunity.pk,
            "title": self.opportunity.title,
            "status": self.opportunity.status,
        }
        return response


class ApplicationStatusActionView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = MyApplicationSerializer
    action = None

    def post(self, request, pk):
        with transaction.atomic():
            role = getattr(request.user, "role", None)
            if role == User.Role.ORGANIZATION_SUPPORT:
                scoped_applications = Application.objects.filter(
                    opportunity__organization_id=request.user.organization_id
                )
            elif role == User.Role.GLOBAL_ADMIN:
                scoped_applications = Application.objects.all()
            else:
                scoped_applications = Application.objects.filter(
                    Q(opportunity__organization_id=request.user.organization_id)
                    | Q(applicant=request.user)
                )
            application = get_object_or_404(
                scoped_applications.select_for_update().select_related(
                    "opportunity",
                    "applicant",
                ),
                pk=pk,
            )
            opportunity = get_object_or_404(
                filter_opportunities_for_user(
                    Opportunity.objects.select_for_update(),
                    request.user,
                ),
                pk=application.opportunity_id,
            )

            if self.action == Application.Status.WITHDRAWN:
                if application.applicant_id != request.user.pk:
                    raise PermissionDenied("فقط صاحب درخواست می‌تواند آن را پس بگیرد.")
            elif opportunity.owner_id != request.user.pk:
                raise PermissionDenied(
                    "فقط صاحب فرصت می‌تواند وضعیت درخواست را تغییر دهد."
                )

            allowed_statuses = {Application.Status.PENDING}
            if self.action == Application.Status.ACCEPTED:
                allowed_statuses.add(Application.Status.REJECTED)
            elif self.action == Application.Status.REJECTED:
                allowed_statuses.add(Application.Status.ACCEPTED)

            if application.status not in allowed_statuses:
                message = (
                    "فقط درخواست‌های در انتظار قابل تغییر هستند."
                    if self.action == Application.Status.WITHDRAWN
                    else (
                        "فقط درخواست‌های در انتظار یا با وضعیت مخالف "
                        "قابل تغییر هستند."
                    )
                )
                raise serializers.ValidationError(
                    {"status": message}
                )
            if (
                self.action == Application.Status.ACCEPTED
                and opportunity.status != Opportunity.Status.PUBLISHED
            ):
                raise serializers.ValidationError(
                    {"opportunity": "فقط درخواست‌های فرصت منتشرشده قابل پذیرش هستند."}
                )
            if (
                opportunity.moderation_status
                == Opportunity.ModerationStatus.SUSPENDED
                and self.action == Application.Status.ACCEPTED
            ):
                raise serializers.ValidationError(
                    {"opportunity": "فرصت تعلیق‌شده قابل پذیرش درخواست نیست."}
                )

            application.status = self.action
            application.save(update_fields=["status", "status_updated_at"])
            if self.action == Application.Status.ACCEPTED:
                create_notification(
                    recipient=application.applicant,
                    title="درخواست شما پذیرفته شد",
                    message=f'درخواست شما برای فرصت "{application.opportunity.title}" پذیرفته شد.',
                    event_type="application_accepted",
                    action={
                        "type": "navigate",
                        "target_type": "opportunity",
                        "target_id": application.opportunity_id,
                    },
                    dedupe_key=f"application-status:{application.pk}:accepted",
                )
            elif self.action == Application.Status.REJECTED:
                create_notification(
                    recipient=application.applicant,
                    title="نتیجه درخواست شما",
                    message=f'درخواست شما برای فرصت "{application.opportunity.title}" رد شد.',
                    event_type="application_rejected",
                    action={
                        "type": "navigate",
                        "target_type": "opportunity",
                        "target_id": application.opportunity_id,
                    },
                    dedupe_key=f"application-status:{application.pk}:rejected",
                )
            if self.action in (
                Application.Status.ACCEPTED,
                Application.Status.REJECTED,
            ):
                transaction.on_commit(
                    lambda application_id=application.pk, target=self.action: (
                        send_application_status_email(application_id, target)
                    ),
                    robust=True,
                )
        return Response(
            MyApplicationSerializer(
                application,
                context={"request": request},
            ).data
        )


class ApplicationWithdrawView(ApplicationStatusActionView):
    action = Application.Status.WITHDRAWN


class ApplicationAcceptView(ApplicationStatusActionView):
    action = Application.Status.ACCEPTED


class ApplicationRejectView(ApplicationStatusActionView):
    action = Application.Status.REJECTED
