from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import generics, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.applications.models import Application
from apps.notifications.services import create_notification
from apps.opportunities.models import Opportunity
from apps.users.eligibility import is_eligible_member
from apps.users.models import User
from apps.users.organization_isolation import (
    filter_opportunities_for_user,
    filter_users_for_user,
)
from apps.users.permissions import IsMember

from .email_utils import send_invitation_email
from .models import Invitation
from .serializers import InvitationAcceptanceSerializer, InvitationCreateSerializer, InvitationSerializer


class InvitationPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50


class InvitationSendView(APIView):
    permission_classes = [IsAuthenticated, IsMember]
    serializer_class = InvitationCreateSerializer

    @extend_schema(
        request=InvitationCreateSerializer,
        responses={201: InvitationSerializer},
    )
    def post(self, request):
        serializer = InvitationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        opportunity = None
        invitee = None
        previous_invitation_status = None

        try:
            with transaction.atomic():
                opportunity = get_object_or_404(
                    filter_opportunities_for_user(
                        Opportunity.objects.select_for_update().select_related(
                            "organization",
                            "owner",
                        ),
                        request.user,
                    ),
                    pk=serializer.validated_data["opportunity_id"],
                )
                if opportunity.owner_id != request.user.pk:
                    raise PermissionDenied(
                        "فقط صاحب فرصت می‌تواند دعوت ارسال کند."
                    )
                if not is_eligible_member(
                    opportunity.owner,
                    opportunity.organization_id,
                ):
                    raise PermissionDenied(
                        "فقط عضو واجد شرایط می‌تواند دعوت ارسال کند."
                    )
                if (
                    opportunity.status != Opportunity.Status.PUBLISHED
                    or opportunity.moderation_status
                    != Opportunity.ModerationStatus.NORMAL
                    or not opportunity.organization.is_active
                ):
                    raise serializers.ValidationError(
                        {
                            "opportunity_id": (
                                "این فرصت واجد شرایط دریافت دعوت نیست."
                            )
                        }
                    )

                invitee = get_object_or_404(
                    filter_users_for_user(
                        User.objects.filter(
                            role=User.Role.MEMBER,
                            profile__isnull=False,
                        ).select_related("organization"),
                        request.user,
                    ),
                    pk=serializer.validated_data["invitee_id"],
                )
                if invitee.pk == opportunity.owner_id:
                    raise serializers.ValidationError(
                        {"invitee_id": "نمی‌توانید خودتان را دعوت کنید."}
                    )
                if not is_eligible_member(invitee, opportunity.organization_id):
                    raise serializers.ValidationError(
                        {"invitee_id": "دعوت‌شونده عضو واجد شرایطی نیست."}
                    )

                application = Application.objects.filter(
                    opportunity=opportunity, applicant=invitee,
                ).order_by("-applied_at", "-pk").first()
                if application:
                    return Response(
                        {
                            "code": "user_already_applied",
                            "detail": "این کاربر قبلاً برای این فرصت درخواست ارسال کرده است.",
                            "application_id": application.pk,
                            "application_status": application.status,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                existing_invitation = Invitation.objects.filter(
                    opportunity=opportunity,
                    invitee=invitee,
                    status__in=[Invitation.Status.PENDING, Invitation.Status.ACCEPTED],
                ).order_by("-created_at", "-pk").first()
                if existing_invitation:
                    return Response(
                        {
                            "code": "user_already_invited",
                            "detail": "این کاربر قبلاً برای این فرصت دعوت شده است.",
                            "invitation_status": existing_invitation.status,
                            "invitation_id": existing_invitation.pk,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                previous_invitation_status = Invitation.objects.filter(
                    opportunity=opportunity, invitee=invitee,
                ).order_by("-created_at", "-pk").values_list("status", flat=True).first()
                invitation = Invitation.objects.create(
                    opportunity=opportunity,
                    inviter=opportunity.owner,
                    invitee=invitee,
                )
                create_notification(
                    recipient=invitee,
                    title="دعوت جدید برای همکاری",
                    message=(
                        f'برای همکاری در فرصت "{opportunity.title}" دعوت شده‌اید.'
                    ),
                    event_type="invitation_received",
                    action={
                        "type": "navigate",
                        "target_type": "opportunity",
                        "target_id": opportunity.pk,
                        "section": "invitations",
                    },
                    dedupe_key=f"invitation-received:{invitation.pk}",
                )
                transaction.on_commit(
                    lambda invitation_id=invitation.pk: send_invitation_email(
                        invitation_id
                    ),
                    robust=True,
                )
        except IntegrityError:
            if (
                opportunity is not None
                and invitee is not None
                and Invitation.objects.filter(
                    opportunity=opportunity,
                    invitee=invitee,
                    status=Invitation.Status.PENDING,
                ).exists()
            ):
                return Response(
                    {"code": "user_already_invited", "detail": "برای این کاربر دعوت در انتظار پاسخ وجود دارد.", "invitation_status": "pending"},
                    status=status.HTTP_409_CONFLICT,
                )
            raise

        response_data = dict(InvitationSerializer(invitation).data)
        response_data["previous_invitation_status"] = previous_invitation_status
        return Response(
            response_data,
            status=status.HTTP_201_CREATED,
        )


class ReceivedInvitationListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = InvitationSerializer
    pagination_class = InvitationPagination

    def get_queryset(self):
        organization_id = self.request.user.organization_id
        if organization_id is None:
            return Invitation.objects.none()
        return (
            Invitation.objects.filter(
                invitee=self.request.user,
                opportunity__organization_id=organization_id,
                opportunity__organization__is_active=True,
            )
            .select_related("opportunity", "inviter", "invitee")
            .order_by("-created_at", "-pk")
        )

    @extend_schema(responses={200: InvitationSerializer(many=True)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class SentInvitationListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsMember]
    serializer_class = InvitationSerializer
    pagination_class = InvitationPagination

    def get_queryset(self):
        user = self.request.user
        if not is_eligible_member(user, user.organization_id):
            raise PermissionDenied(
                "فقط اعضای واجد شرایط می‌توانند دعوت‌های ارسال‌شده را ببینند."
            )
        return (
            Invitation.objects.filter(
                inviter=user,
                opportunity__owner=user,
                opportunity__organization_id=user.organization_id,
                opportunity__organization__is_active=True,
            )
            .select_related("opportunity", "inviter", "invitee")
            .order_by("-created_at", "-pk")
        )

    @extend_schema(responses={200: InvitationSerializer(many=True)})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class InvitationResponseView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = InvitationSerializer
    response_status: str

    def post(self, request, pk):
        opportunity_id = None
        try:
            with transaction.atomic():
                invitation = get_object_or_404(
                    Invitation.objects.select_for_update(of=("self",)).select_related(
                        "opportunity", "inviter", "invitee",
                    ),
                    pk=pk,
                    invitee=request.user,
                )
                if invitation.status != Invitation.Status.PENDING:
                    raise serializers.ValidationError(
                        {"detail": "وضعیت این دعوت قبلاً مشخص شده است."}
                    )

                accepted = self.response_status == Invitation.Status.ACCEPTED
                application = None
                if accepted:
                    if request.user.role != User.Role.MEMBER:
                        raise PermissionDenied("فقط کاربران عادی می‌توانند درخواست ارسال کنند.")
                    opportunity = get_object_or_404(
                        filter_opportunities_for_user(
                            Opportunity.objects.select_for_update(), request.user,
                        ),
                        pk=invitation.opportunity_id,
                    )
                    opportunity_id = opportunity.pk
                    if opportunity.moderation_status == Opportunity.ModerationStatus.SUSPENDED:
                        raise serializers.ValidationError({"opportunity": "این فرصت تعلیق‌شده است."})
                    if opportunity.status != Opportunity.Status.PUBLISHED:
                        raise serializers.ValidationError({"opportunity": "فقط فرصت‌های منتشرشده درخواست می‌پذیرند."})
                    if opportunity.owner_id == request.user.pk:
                        raise serializers.ValidationError({"opportunity": "نمی‌توانید برای فرصت خودتان درخواست ارسال کنید."})
                    if Application.objects.filter(opportunity=opportunity, applicant=request.user).exists():
                        raise serializers.ValidationError({"detail": "برای این فرصت قبلاً درخواست ارسال کرده‌اید."})
                    application = Application.objects.create(
                        opportunity=opportunity, applicant=request.user, status=Application.Status.PENDING,
                    )

                invitation.status = self.response_status
                invitation.save(update_fields=["status", "updated_at"])
                create_notification(
                    recipient=opportunity.owner if accepted else invitation.inviter,
                    title="پاسخ به دعوت همکاری",
                    message=(
                        f'دعوت فرصت "{invitation.opportunity.title}" پذیرفته شد و درخواست جدیدی ثبت شد.'
                        if accepted else f'دعوت شما برای فرصت "{invitation.opportunity.title}" رد شد.'
                    ),
                    event_type="invitation_accepted" if accepted else "invitation_declined",
                    action={
                        "type": "navigate", "target_type": "opportunity",
                        "target_id": invitation.opportunity_id,
                        "section": "applications" if accepted else "invitations",
                    },
                    dedupe_key=f"invitation-{self.response_status}:{invitation.pk}",
                )
        except IntegrityError as error:
            if opportunity_id is not None and Application.objects.filter(
                opportunity_id=opportunity_id, applicant=request.user,
            ).exists():
                raise serializers.ValidationError({"detail": "برای این فرصت قبلاً درخواست ارسال کرده‌اید."}) from error
            raise

        if accepted:
            return Response(InvitationAcceptanceSerializer({"invitation": invitation, "application": application}).data)
        return Response(InvitationSerializer(invitation).data)


class InvitationAcceptView(InvitationResponseView):
    response_status = Invitation.Status.ACCEPTED

    @extend_schema(request=None, responses={200: InvitationAcceptanceSerializer})
    def post(self, request, pk):
        return super().post(request, pk)


class InvitationDeclineView(InvitationResponseView):
    response_status = Invitation.Status.DECLINED

    @extend_schema(request=None, responses={200: InvitationSerializer})
    def post(self, request, pk):
        return super().post(request, pk)
