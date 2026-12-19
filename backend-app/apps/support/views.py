from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.models import User
from apps.users.organization_isolation import filter_support_tickets_for_user
from apps.users.pagination import PublicProfilePagination
from apps.users.permissions import IsGlobalAdminOrOrganizationSupport, IsMember
from apps.notifications.services import create_notification

from .email_utils import (
    MEMBER_REPLIED,
    STAFF_REPLIED,
    TICKET_CREATED,
    TICKET_RESOLVED,
    eligible_support_users,
    send_ticket_notification,
)
from .models import (
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
    TicketType,
)
from .serializers import (
    SupportTicketAssignmentSerializer,
    SupportTicketCreateSerializer,
    SupportTicketDetailSerializer,
    SupportTicketListSerializer,
    SupportTicketMessageCreateSerializer,
    SupportTicketMessageSerializer,
    TicketTypeSerializer,
)


TICKET_FILTER_PARAMETERS = [
    OpenApiParameter(
        "status",
        str,
        OpenApiParameter.QUERY,
        enum=SupportTicket.Status.values,
    ),
    OpenApiParameter(
        "ticket_type",
        str,
        OpenApiParameter.QUERY,
        description="Ticket type ID.",
    ),
    OpenApiParameter(
        "priority",
        str,
        OpenApiParameter.QUERY,
        enum=SupportTicket.Priority.values,
    ),
    OpenApiParameter(
        "assigned_to",
        str,
        OpenApiParameter.QUERY,
        description="Support user ID or 'unassigned'.",
    ),
]


def _ticket_queryset_for_user(user, lock=False):
    queryset = filter_support_tickets_for_user(
        SupportTicket.objects.all(),
        user,
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    return queryset.select_related(
        "organization",
        "ticket_type",
        "created_by",
        "assigned_to",
    )


def _get_ticket_for_user(user, ticket_id, lock=False):
    return get_object_or_404(
        _ticket_queryset_for_user(user, lock=lock).prefetch_related(
            "messages__sender",
            "events",
        ),
        pk=ticket_id,
    )


def _record_ticket_event(ticket, actor, event_type, description):
    return SupportTicketEvent.objects.create(
        ticket=ticket,
        actor=actor,
        event_type=event_type,
        description=description,
    )


def _notify_eligible_support_users(ticket):
    recipients = eligible_support_users(
        ticket.organization_id,
        ticket.ticket_type_id,
    ).distinct()
    for recipient in recipients:
        create_notification(
            recipient=recipient,
            title="درخواست پشتیبانی جدید نیاز به بررسی دارد",
            message=f'درخواست "{ticket.subject}" نیازمند بررسی است.',
            event_type="ticket_created",
            action={
                "type": "navigate",
                "target_type": "ticket",
                "target_id": ticket.pk,
            },
            dedupe_key=f"ticket-created:{ticket.pk}:{recipient.pk}",
        )


def _ticket_detail_response(ticket, request, response_status=status.HTTP_200_OK):
    return Response(
        SupportTicketDetailSerializer(
            ticket,
            context={"request": request},
        ).data,
        status=response_status,
    )


class SupportTicketListCreateView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = SupportTicketListSerializer
    pagination_class = PublicProfilePagination

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsMember()]
        return [IsAuthenticated()]

    def get_serializer_class(self):
        if self.request.method == "POST":
            return SupportTicketCreateSerializer
        return SupportTicketListSerializer

    def get_queryset(self):
        queryset = filter_support_tickets_for_user(
            SupportTicket.objects.all(),
            self.request.user,
        )
        filters = (
            ("status", SupportTicket.Status.values),
            ("priority", SupportTicket.Priority.values),
        )
        for field, valid_values in filters:
            value = self.request.query_params.get(field)
            if value:
                if value not in valid_values:
                    raise serializers.ValidationError(
                        {field: "Invalid filter value."}
                    )
                queryset = queryset.filter(**{field: value})

        ticket_type_id = self.request.query_params.get("ticket_type")
        if ticket_type_id:
            try:
                ticket_type_id = int(ticket_type_id)
            except (TypeError, ValueError) as error:
                raise serializers.ValidationError(
                    {"ticket_type": "Use a ticket type ID."}
                ) from error
            if ticket_type_id < 1:
                raise serializers.ValidationError(
                    {"ticket_type": "Use a positive ticket type ID."}
                )
            queryset = queryset.filter(ticket_type_id=ticket_type_id)

        assigned_to = self.request.query_params.get("assigned_to")
        if assigned_to:
            if assigned_to == "unassigned":
                queryset = queryset.filter(assigned_to__isnull=True)
            else:
                try:
                    assignee_id = int(assigned_to)
                except (TypeError, ValueError) as error:
                    raise serializers.ValidationError(
                        {"assigned_to": "Use a Support user ID or 'unassigned'."}
                    ) from error
                if assignee_id < 1:
                    raise serializers.ValidationError(
                        {"assigned_to": "Use a positive Support user ID."}
                    )
                queryset = queryset.filter(assigned_to_id=assignee_id)

        return queryset.order_by("-updated_at", "-pk")

    @extend_schema(
        parameters=TICKET_FILTER_PARAMETERS,
        responses={200: SupportTicketListSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=SupportTicketCreateSerializer,
        responses={201: SupportTicketDetailSerializer},
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            ticket_type = serializer.validated_data["ticket_type"]
            ticket = SupportTicket.objects.create(
                organization=ticket_type.organization,
                created_by=request.user,
                subject=serializer.validated_data["subject"],
                ticket_type=ticket_type,
                description=serializer.validated_data["description"],
                priority=SupportTicket.Priority.NORMAL,
                status=SupportTicket.Status.OPEN,
            )
            _record_ticket_event(
                ticket,
                request.user,
                SupportTicketEvent.EventType.CREATED,
                "درخواست پشتیبانی ایجاد شد.",
            )
            _notify_eligible_support_users(ticket)
            transaction.on_commit(
                lambda ticket_id=ticket.pk: send_ticket_notification(
                    ticket_id,
                    TICKET_CREATED,
                ),
                robust=True,
            )
        return _ticket_detail_response(
            ticket,
            request,
            response_status=status.HTTP_201_CREATED,
        )


class TicketTypeListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = TicketTypeSerializer

    def get_queryset(self):
        user = self.request.user
        queryset = TicketType.objects.all()
        if user.role == User.Role.MEMBER:
            queryset = queryset.filter(organization_id=user.organization_id, is_active=True)
        elif user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=user.organization_id,
                support_specializations__support_user_id=user.pk,
            )
        elif user.role != User.Role.GLOBAL_ADMIN:
            queryset = queryset.none()
        return queryset.order_by("name", "pk")


class SupportTicketDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = SupportTicketDetailSerializer
    lookup_url_kwarg = "ticket_id"

    def get_queryset(self):
        return _ticket_queryset_for_user(self.request.user).prefetch_related(
            "messages__sender",
            "events",
        )

    @extend_schema(responses={200: SupportTicketDetailSerializer})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class SupportTicketMessageView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: SupportTicketMessageSerializer(many=True)})
    def get(self, request, ticket_id):
        ticket = _get_ticket_for_user(request.user, ticket_id)
        messages = ticket.messages.select_related("sender").all()
        return Response(
            SupportTicketMessageSerializer(messages, many=True).data
        )

    @extend_schema(
        request=SupportTicketMessageCreateSerializer,
        responses={201: SupportTicketMessageSerializer},
    )
    def post(self, request, ticket_id):
        serializer = SupportTicketMessageCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            ticket = _get_ticket_for_user(
                request.user,
                ticket_id,
                lock=True,
            )
            if ticket.status == SupportTicket.Status.CLOSED:
                raise serializers.ValidationError(
                    {"status": "Closed tickets must be reopened before replying."}
                )

            message = SupportTicketMessage.objects.create(
                ticket=ticket,
                sender=request.user,
                message=serializer.validated_data["message"],
            )
            if request.user.role == User.Role.MEMBER:
                notification_type = MEMBER_REPLIED
                ticket.status = SupportTicket.Status.IN_PROGRESS
            else:
                notification_type = STAFF_REPLIED
                ticket.status = SupportTicket.Status.WAITING_FOR_USER
            ticket.resolved_at = None
            ticket.closed_at = None
            ticket.save(
                update_fields=[
                    "status",
                    "resolved_at",
                    "closed_at",
                    "updated_at",
                ]
            )
            eligible_assignee = None
            if request.user.role == User.Role.MEMBER and ticket.assigned_to_id:
                eligible_assignee = eligible_support_users(
                    ticket.organization_id,
                    ticket.ticket_type_id,
                ).filter(pk=ticket.assigned_to_id).first()
            if eligible_assignee is not None:
                create_notification(
                    recipient=eligible_assignee,
                    title="پاسخ جدید از عضو",
                    message=f'عضو به درخواست "{ticket.subject}" پاسخ داد.',
                    event_type="ticket_member_reply",
                    action={
                        "type": "navigate",
                        "target_type": "ticket",
                        "target_id": ticket.pk,
                    },
                    dedupe_key=f"ticket-member-reply:{message.pk}",
                )
            elif request.user.role == User.Role.ORGANIZATION_SUPPORT:
                create_notification(
                    recipient=ticket.created_by,
                    title="پاسخ جدید به درخواست پشتیبانی",
                    message=f'تیم پشتیبانی به درخواست "{ticket.subject}" پاسخ داد.',
                    event_type="support_reply",
                    action={
                        "type": "navigate",
                        "target_type": "ticket",
                        "target_id": ticket.pk,
                    },
                    dedupe_key=f"support-reply:{message.pk}",
                )
            transaction.on_commit(
                lambda current_ticket_id=ticket.pk, current_message_id=message.pk: (
                    send_ticket_notification(
                        current_ticket_id,
                        notification_type,
                        message_id=current_message_id,
                    )
                ),
                robust=True,
            )

        return Response(
            SupportTicketMessageSerializer(message).data,
            status=status.HTTP_201_CREATED,
        )


class SupportTicketAssignView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]

    @extend_schema(
        request=SupportTicketAssignmentSerializer,
        responses={200: SupportTicketDetailSerializer},
    )
    def post(self, request, ticket_id):
        with transaction.atomic():
            ticket = _get_ticket_for_user(request.user, ticket_id, lock=True)
            if ticket.status == SupportTicket.Status.CLOSED:
                raise serializers.ValidationError(
                    {"status": "Closed tickets must be reopened before assignment."}
                )

            serializer = SupportTicketAssignmentSerializer(
                data=request.data,
                context={"ticket": ticket},
            )
            serializer.is_valid(raise_exception=True)
            assigned_to = serializer.validated_data["assigned_to"]
            if ticket.assigned_to_id == getattr(assigned_to, "pk", None):
                raise serializers.ValidationError(
                    {"assigned_to": "Ticket already has this assignment."}
                )

            ticket.assigned_to = assigned_to
            ticket.save(update_fields=["assigned_to", "updated_at"])
            if assigned_to is None:
                event_type = SupportTicketEvent.EventType.UNASSIGNED
                description = "ارجاع درخواست برداشته شد."
            else:
                event_type = SupportTicketEvent.EventType.ASSIGNED
                description = "درخواست به کارشناس پشتیبانی ارجاع شد."
                create_notification(
                    recipient=assigned_to,
                    title="درخواست پشتیبانی به شما ارجاع شد",
                    message=f'درخواست "{ticket.subject}" به شما ارجاع شد.',
                    event_type="ticket_assigned",
                    action={
                        "type": "navigate",
                        "target_type": "ticket",
                        "target_id": ticket.pk,
                    },
                    dedupe_key=f"ticket-assigned:{ticket.pk}:{assigned_to.pk}",
                )
            _record_ticket_event(ticket, request.user, event_type, description)

        return _ticket_detail_response(ticket, request)


class SupportTicketResolveView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    serializer_class = SupportTicketDetailSerializer

    @extend_schema(request=None, responses={200: SupportTicketDetailSerializer})
    def post(self, request, ticket_id):
        with transaction.atomic():
            ticket = _get_ticket_for_user(request.user, ticket_id, lock=True)
            if ticket.status not in (
                SupportTicket.Status.OPEN,
                SupportTicket.Status.IN_PROGRESS,
                SupportTicket.Status.WAITING_FOR_USER,
            ):
                raise serializers.ValidationError(
                    {"status": "Only active tickets can be resolved."}
                )
            ticket.status = SupportTicket.Status.RESOLVED
            ticket.resolved_at = timezone.now()
            ticket.closed_at = None
            ticket.save(
                update_fields=["status", "resolved_at", "closed_at", "updated_at"]
            )
            _record_ticket_event(
                ticket,
                request.user,
                SupportTicketEvent.EventType.RESOLVED,
                "درخواست پشتیبانی حل شد.",
            )
            create_notification(
                recipient=ticket.created_by,
                title="درخواست پشتیبانی حل شد",
                message=f'درخواست "{ticket.subject}" حل شد.',
                event_type="ticket_resolved",
                action={
                    "type": "navigate",
                    "target_type": "ticket",
                    "target_id": ticket.pk,
                },
                dedupe_key=f"ticket-status:{ticket.pk}:resolved",
            )
            transaction.on_commit(
                lambda ticket_id=ticket.pk: send_ticket_notification(
                    ticket_id,
                    TICKET_RESOLVED,
                ),
                robust=True,
            )
        return _ticket_detail_response(ticket, request)


class SupportTicketCloseView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = SupportTicketDetailSerializer

    @extend_schema(request=None, responses={200: SupportTicketDetailSerializer})
    def post(self, request, ticket_id):
        with transaction.atomic():
            ticket = _get_ticket_for_user(request.user, ticket_id, lock=True)
            if ticket.status == SupportTicket.Status.CLOSED:
                raise serializers.ValidationError(
                    {"status": "Ticket is already closed."}
                )

            if request.user.role == User.Role.MEMBER:
                if ticket.status != SupportTicket.Status.RESOLVED:
                    raise serializers.ValidationError(
                        {"status": "Members can close only resolved tickets."}
                    )
            elif request.user.role not in (
                User.Role.ORGANIZATION_SUPPORT,
                User.Role.GLOBAL_ADMIN,
            ):
                raise PermissionDenied("You cannot close this ticket.")

            ticket.status = SupportTicket.Status.CLOSED
            ticket.closed_at = timezone.now()
            ticket.save(update_fields=["status", "closed_at", "updated_at"])
            _record_ticket_event(
                ticket,
                request.user,
                SupportTicketEvent.EventType.CLOSED,
                "درخواست پشتیبانی بسته شد.",
            )
            create_notification(
                recipient=ticket.created_by,
                title="درخواست پشتیبانی بسته شد",
                message=f'درخواست "{ticket.subject}" بسته شد.',
                event_type="ticket_closed",
                action={
                    "type": "navigate",
                    "target_type": "ticket",
                    "target_id": ticket.pk,
                },
                dedupe_key=f"ticket-status:{ticket.pk}:closed",
            )
        return _ticket_detail_response(ticket, request)


class SupportTicketReopenView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    serializer_class = SupportTicketDetailSerializer

    @extend_schema(request=None, responses={200: SupportTicketDetailSerializer})
    def post(self, request, ticket_id):
        with transaction.atomic():
            ticket = _get_ticket_for_user(request.user, ticket_id, lock=True)
            if ticket.status != SupportTicket.Status.CLOSED:
                raise serializers.ValidationError(
                    {"status": "Only closed tickets can be reopened."}
                )
            ticket.status = SupportTicket.Status.IN_PROGRESS
            ticket.resolved_at = None
            ticket.closed_at = None
            ticket.save(
                update_fields=["status", "resolved_at", "closed_at", "updated_at"]
            )
            _record_ticket_event(
                ticket,
                request.user,
                SupportTicketEvent.EventType.REOPENED,
                "درخواست پشتیبانی دوباره باز شد.",
            )
        return _ticket_detail_response(ticket, request)
