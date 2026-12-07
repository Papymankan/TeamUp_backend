from collections.abc import Mapping

from rest_framework import serializers

from apps.users.models import User

from .models import (
    SupportSpecialization,
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
    TicketType,
)


class StrictSupportInputMixin:
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown_fields = set(data) - set(self.fields)
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: "This field is not allowed."
                        for field in sorted(unknown_fields)
                    }
                )
        return super().to_internal_value(data)


class SupportTicketCreateSerializer(
    StrictSupportInputMixin,
    serializers.ModelSerializer,
):
    subject = serializers.CharField(max_length=200, trim_whitespace=True)
    description = serializers.CharField(max_length=10000, trim_whitespace=True)
    ticket_type = serializers.PrimaryKeyRelatedField(
        queryset=TicketType.objects.filter(is_active=True)
    )

    class Meta:
        model = SupportTicket
        fields = ("subject", "ticket_type", "description")

    def validate_ticket_type(self, ticket_type):
        request = self.context["request"]
        if ticket_type.organization_id != request.user.organization_id:
            raise serializers.ValidationError(
                "Ticket type must belong to your organization."
            )
        return ticket_type

    def validate_subject(self, value):
        if not value.strip():
            raise serializers.ValidationError("Subject cannot be empty.")
        return value.strip()

    def validate_description(self, value):
        if not value.strip():
            raise serializers.ValidationError("Description cannot be empty.")
        return value.strip()


class SupportTicketMessageCreateSerializer(
    StrictSupportInputMixin,
    serializers.Serializer,
):
    message = serializers.CharField(
        max_length=10000,
        trim_whitespace=True,
        allow_blank=False,
    )

    def validate_message(self, value):
        if not value.strip():
            raise serializers.ValidationError("Message cannot be empty.")
        return value.strip()


class SupportTicketParticipantSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("id", "first_name", "last_name", "role")
        read_only_fields = fields


class TicketTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = TicketType
        fields = ("id", "name", "slug", "description")
        read_only_fields = fields


class SupportTicketMessageSerializer(serializers.ModelSerializer):
    sender_id = serializers.IntegerField(read_only=True)
    sender_name = serializers.SerializerMethodField()

    class Meta:
        model = SupportTicketMessage
        fields = ("id", "sender_id", "sender_name", "message", "created_at")
        read_only_fields = fields

    def get_sender_name(self, obj) -> str:
        name = f"{obj.sender.first_name} {obj.sender.last_name}".strip()
        return name or "TeamUp user"


class SupportTicketEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportTicketEvent
        fields = ("id", "event_type", "description", "created_at")
        read_only_fields = fields


class SupportTicketListSerializer(serializers.ModelSerializer):
    created_by_id = serializers.IntegerField(read_only=True)
    assigned_to_id = serializers.IntegerField(read_only=True, allow_null=True)
    ticket_type = TicketTypeSerializer(read_only=True)

    class Meta:
        model = SupportTicket
        fields = (
            "id",
            "created_by_id",
            "assigned_to_id",
            "subject",
            "ticket_type",
            "priority",
            "status",
            "created_at",
            "updated_at",
            "resolved_at",
            "closed_at",
        )
        read_only_fields = fields


class SupportTicketDetailSerializer(SupportTicketListSerializer):
    organization_id = serializers.IntegerField(read_only=True)
    created_by = SupportTicketParticipantSerializer(read_only=True)
    assigned_to = SupportTicketParticipantSerializer(read_only=True, allow_null=True)
    messages = SupportTicketMessageSerializer(many=True, read_only=True)
    events = SupportTicketEventSerializer(many=True, read_only=True)

    class Meta(SupportTicketListSerializer.Meta):
        fields = SupportTicketListSerializer.Meta.fields + (
            "organization_id",
            "created_by",
            "assigned_to",
            "description",
            "messages",
            "events",
        )
        read_only_fields = fields


class SupportTicketAssignmentSerializer(
    StrictSupportInputMixin,
    serializers.Serializer,
):
    assigned_to = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.select_for_update(),
        allow_null=True,
    )

    def validate_assigned_to(self, user):
        if user is None:
            return None

        user.reconcile_suspension_expiration(save=True)
        ticket = self.context["ticket"]
        if (
            user.role != User.Role.ORGANIZATION_SUPPORT
            or user.organization_id != ticket.organization_id
            or not SupportSpecialization.objects.filter(
                support_user_id=user.pk,
                ticket_type_id=ticket.ticket_type_id,
            ).exists()
            or not user.is_active
            or not user.should_be_active()
            or user.moderation_status != User.ModerationStatus.ACTIVE
        ):
            raise serializers.ValidationError(
                "Assignee must be active Support specialized in this ticket type."
            )
        return user
