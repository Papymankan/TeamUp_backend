import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Case, Q, Value, When
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, serializers, status
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.support.models import SupportSpecialization, SupportTicket, TicketType

from .models import (
    Organization,
    OrganizationManagementAction,
    SupportAccountManagementAction,
    User,
)
from .permissions import IsGlobalAdmin
from .management_serializers import (
    OrganizationManagementSerializer,
    SupportAccountCreateSerializer,
    SupportAccountSerializer,
    SupportAccountUpdateSerializer,
    SupportInvitationResponseSerializer,
    SupportSpecializationCreateSerializer,
    SupportSpecializationSerializer,
    SupportTicketTypeSerializer,
)
from .support_invitations import (
    issue_support_invitation,
    send_support_invitation_email,
    support_user_can_complete_invitation,
)


logger = logging.getLogger(__name__)


class ServiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "The invitation could not be sent. An administrator can retry sending it."
    )
    default_code = "onboarding_unavailable"


class OrganizationListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    serializer_class = OrganizationManagementSerializer
    queryset = Organization.objects.all().order_by("name", "pk")

    @extend_schema(
        responses={200: OrganizationManagementSerializer(many=True)}
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=OrganizationManagementSerializer,
        responses={201: OrganizationManagementSerializer},
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def perform_create(self, serializer):
        try:
            with transaction.atomic():
                organization = serializer.save()
                OrganizationManagementAction.objects.create(
                    actor=self.request.user,
                    organization=organization,
                    action=OrganizationManagementAction.Action.CREATED,
                )
        except IntegrityError as error:
            raise serializers.ValidationError(
                {"slug": "This organization slug is already in use."}
            ) from error


class OrganizationDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    serializer_class = OrganizationManagementSerializer
    queryset = Organization.objects.all()

    def perform_update(self, serializer):
        instance = serializer.instance
        previous = {
            "name": instance.name,
            "slug": instance.slug,
        }
        try:
            with transaction.atomic():
                organization = serializer.save()
                changes = {
                    field: {"from": previous[field], "to": getattr(organization, field)}
                    for field in previous
                    if previous[field] != getattr(organization, field)
                }
                if changes:
                    OrganizationManagementAction.objects.create(
                        actor=self.request.user,
                        organization=organization,
                        action=OrganizationManagementAction.Action.UPDATED,
                        changes=changes,
                    )
        except IntegrityError as error:
            raise serializers.ValidationError(
                {"slug": "This organization slug is already in use."}
            ) from error


class OrganizationActivationView(APIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    active = None

    @extend_schema(request=None, responses={200: OrganizationManagementSerializer})
    def post(self, request, pk):
        with transaction.atomic():
            organization = get_object_or_404(
                Organization.objects.select_for_update(),
                pk=pk,
            )
            if organization.is_active == self.active:
                raise serializers.ValidationError(
                    {"is_active": "Organization already has this status."}
                )

            organization.is_active = self.active
            organization.save(update_fields=("is_active", "updated_at"))
            users = User.objects.filter(organization_id=organization.pk)
            if not self.active:
                users.update(is_active=False)
                action = OrganizationManagementAction.Action.DEACTIVATED
            else:
                eligible = (
                    Q(
                        email_verified=True,
                        approval_status=User.ApprovalStatus.APPROVED,
                        moderation_status=User.ModerationStatus.ACTIVE,
                        role=User.Role.MEMBER,
                    )
                    | Q(
                        email_verified=True,
                        approval_status=User.ApprovalStatus.APPROVED,
                        moderation_status=User.ModerationStatus.ACTIVE,
                        role=User.Role.ORGANIZATION_SUPPORT,
                        support_account_enabled=True,
                    )
                )
                users.update(
                    is_active=Case(
                        When(eligible, then=Value(True)),
                        default=Value(False),
                    )
                )
                action = OrganizationManagementAction.Action.ACTIVATED

            from apps.recommendations.services.change_tracking import mark_user_dirty

            for user_id in users.values_list("pk", flat=True).iterator():
                mark_user_dirty(user_id, using=organization._state.db)

            OrganizationManagementAction.objects.create(
                actor=request.user,
                organization=organization,
                action=action,
            )

        return Response(OrganizationManagementSerializer(organization).data)


class OrganizationActivateView(OrganizationActivationView):
    active = True


class OrganizationDeactivateView(OrganizationActivationView):
    active = False


class SupportAccountListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    serializer_class = SupportAccountSerializer

    def get_queryset(self):
        return User.objects.filter(
            role=User.Role.ORGANIZATION_SUPPORT
        ).select_related("organization").order_by("email", "pk")

    def get_serializer_class(self):
        if self.request.method == "POST":
            return SupportAccountCreateSerializer
        return SupportAccountSerializer

    @extend_schema(
        responses={200: SupportAccountSerializer(many=True)}
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=SupportAccountCreateSerializer,
        responses={
            201: SupportAccountSerializer,
            503: SupportInvitationResponseSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        if not settings.FRONTEND_URL:
            raise ServiceUnavailable()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                organization = Organization.objects.select_for_update().get(
                    pk=serializer.validated_data["organization"].pk
                )
                if not organization.is_active:
                    raise serializers.ValidationError(
                        {"organization": "Support accounts require an active organization."}
                    )
                user = serializer.save(organization=organization)
                invitation_token = issue_support_invitation(user)
                SupportAccountManagementAction.objects.create(
                    actor=request.user,
                    support_user=user,
                    organization=organization,
                    action=SupportAccountManagementAction.Action.CREATED,
                )
        except IntegrityError as error:
            raise serializers.ValidationError(
                {"email": "An account with this email already exists."}
            ) from error
        if not send_support_invitation_email(user, invitation_token):
            raise ServiceUnavailable()
        output = SupportAccountSerializer(user)
        headers = self.get_success_headers(output.data)
        return Response(output.data, status=status.HTTP_201_CREATED, headers=headers)


class SupportAccountInvitationResendView(APIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "support_invitation_resend"

    @extend_schema(
        request=None,
        responses={
            200: SupportInvitationResponseSerializer,
            429: SupportInvitationResponseSerializer,
            503: SupportInvitationResponseSerializer,
        },
    )
    def post(self, request, pk):
        if not settings.FRONTEND_URL:
            raise ServiceUnavailable()

        with transaction.atomic():
            user = get_object_or_404(
                User.objects.select_for_update(of=("self",)).select_related(
                    "organization"
                ),
                pk=pk,
                role=User.Role.ORGANIZATION_SUPPORT,
            )
            if not support_user_can_complete_invitation(user):
                raise serializers.ValidationError(
                    {
                        "detail": (
                            "Only Support accounts that have not completed "
                            "onboarding can receive an invitation."
                        )
                    }
                )

            invitation_token = issue_support_invitation(user)
            SupportAccountManagementAction.objects.create(
                actor=request.user,
                support_user=user,
                organization=user.organization,
                action=(
                    SupportAccountManagementAction.Action.INVITATION_RESENT
                ),
            )

        if not send_support_invitation_email(user, invitation_token):
            raise ServiceUnavailable()
        return Response(
            {"detail": "The Support invitation has been sent."},
            status=status.HTTP_200_OK,
        )


class SupportAccountDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    serializer_class = SupportAccountSerializer
    http_method_names = ["get", "patch", "head", "options"]

    def get_queryset(self):
        return User.objects.filter(
            role=User.Role.ORGANIZATION_SUPPORT
        ).select_related("organization")

    def get_serializer_class(self):
        if self.request.method == "PATCH":
            return SupportAccountUpdateSerializer
        return SupportAccountSerializer

    def perform_update(self, serializer):
        user = serializer.instance
        previous = {
            "first_name": user.first_name,
            "last_name": user.last_name,
        }
        with transaction.atomic():
            user = serializer.save()
            changes = {
                field: {"from": previous[field], "to": getattr(user, field)}
                for field in previous
                if previous[field] != getattr(user, field)
            }
            if changes:
                SupportAccountManagementAction.objects.create(
                    actor=self.request.user,
                    support_user=user,
                    organization=user.organization,
                    action=SupportAccountManagementAction.Action.UPDATED,
                    changes=changes,
                )


class SupportAccountActivationView(APIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    enabled = None

    @extend_schema(request=None, responses={200: SupportAccountSerializer})
    def post(self, request, pk):
        with transaction.atomic():
            user = get_object_or_404(
                User.objects.select_for_update().select_related("organization"),
                pk=pk,
                role=User.Role.ORGANIZATION_SUPPORT,
            )
            if user.support_account_enabled == self.enabled:
                raise serializers.ValidationError(
                    {"support_account_enabled": "Support account already has this status."}
                )
            user.support_account_enabled = self.enabled
            user.save(update_fields=("support_account_enabled",))
            SupportAccountManagementAction.objects.create(
                actor=request.user,
                support_user=user,
                organization=user.organization,
                action=(
                    SupportAccountManagementAction.Action.ACTIVATED
                    if self.enabled
                    else SupportAccountManagementAction.Action.DEACTIVATED
                ),
            )
        return Response(SupportAccountSerializer(user).data)


class SupportAccountActivateView(SupportAccountActivationView):
    enabled = True


class SupportAccountDeactivateView(SupportAccountActivationView):
    enabled = False


class OrganizationTicketTypeListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]
    serializer_class = SupportTicketTypeSerializer

    def get_queryset(self):
        organization = get_object_or_404(
            Organization,
            pk=self.kwargs["organization_id"],
        )
        return TicketType.objects.filter(
            organization=organization,
            is_active=True,
        ).order_by("name", "pk")


class SupportAccountSpecializationListCreateView(APIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]

    def get_support_user(self, pk, lock=False):
        queryset = User.objects.filter(role=User.Role.ORGANIZATION_SUPPORT)
        if lock:
            queryset = queryset.select_for_update()
        return get_object_or_404(queryset, pk=pk)

    @extend_schema(responses={200: SupportSpecializationSerializer(many=True)})
    def get(self, request, pk):
        user = self.get_support_user(pk)
        specializations = SupportSpecialization.objects.filter(
            support_user=user
        ).select_related("ticket_type").order_by("ticket_type__name", "pk")
        return Response(
            SupportSpecializationSerializer(specializations, many=True).data
        )

    @extend_schema(
        request=SupportSpecializationCreateSerializer,
        responses={201: SupportSpecializationSerializer},
    )
    def post(self, request, pk):
        with transaction.atomic():
            user = self.get_support_user(pk, lock=True)
            serializer = SupportSpecializationCreateSerializer(
                data=request.data,
                context={"support_user": user},
            )
            serializer.is_valid(raise_exception=True)
            ticket_type = serializer.validated_data["ticket_type"]
            specialization = SupportSpecialization.objects.create(
                support_user=user,
                ticket_type=ticket_type,
            )
            SupportAccountManagementAction.objects.create(
                actor=request.user,
                support_user=user,
                organization_id=user.organization_id,
                ticket_type=ticket_type,
                action=(
                    SupportAccountManagementAction.Action.SPECIALIZATION_ASSIGNED
                ),
            )
        return Response(
            SupportSpecializationSerializer(specialization).data,
            status=status.HTTP_201_CREATED,
        )


class SupportAccountSpecializationDeleteView(APIView):
    permission_classes = [IsAuthenticated, IsGlobalAdmin]

    @extend_schema(request=None, responses={204: None})
    def delete(self, request, pk, ticket_type_id):
        with transaction.atomic():
            user = get_object_or_404(
                User.objects.select_for_update(),
                pk=pk,
                role=User.Role.ORGANIZATION_SUPPORT,
            )
            specialization = get_object_or_404(
                SupportSpecialization.objects.select_for_update().select_related(
                    "ticket_type"
                ),
                support_user=user,
                ticket_type_id=ticket_type_id,
                ticket_type__organization_id=user.organization_id,
            )
            if SupportTicket.objects.filter(
                assigned_to=user,
                ticket_type_id=ticket_type_id,
            ).exists():
                raise serializers.ValidationError(
                    {
                        "ticket_type": (
                            "Reassign or unassign this Support user's tickets "
                            "before removing the specialization."
                        )
                    }
                )
            SupportAccountManagementAction.objects.create(
                actor=request.user,
                support_user=user,
                organization_id=user.organization_id,
                ticket_type=specialization.ticket_type,
                action=(
                    SupportAccountManagementAction.Action.SPECIALIZATION_REMOVED
                ),
            )
            specialization.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

