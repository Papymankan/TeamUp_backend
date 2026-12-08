from rest_framework import serializers

from apps.support.models import SupportSpecialization, TicketType

from .models import Organization, User
from .serializers import StrictInputMixin, normalize_email


class OrganizationManagementSerializer(
    StrictInputMixin,
    serializers.ModelSerializer,
):
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    slug = serializers.SlugField(max_length=255)

    class Meta:
        model = Organization
        fields = ("id", "name", "slug", "is_active", "created_at", "updated_at")
        read_only_fields = ("id", "is_active", "created_at", "updated_at")

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Organization name cannot be empty.")
        return value

    def validate_slug(self, value):
        queryset = Organization.objects.filter(slug__iexact=value)
        if self.instance is not None:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise serializers.ValidationError("This organization slug is already in use.")
        return value


class SupportAccountCreateSerializer(
    StrictInputMixin,
    serializers.Serializer,
):
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150, trim_whitespace=True)
    last_name = serializers.CharField(max_length=150, trim_whitespace=True)
    organization = serializers.PrimaryKeyRelatedField(
        queryset=Organization.objects.filter(is_active=True)
    )

    def validate_email(self, value):
        email = normalize_email(value)
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError("This email is already in use.")
        return email

    def validate_first_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("First name cannot be empty.")
        return value.strip()

    def validate_last_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("Last name cannot be empty.")
        return value.strip()

    def create(self, validated_data):
        return User.objects.create_user(
            password=None,
            role=User.Role.ORGANIZATION_SUPPORT,
            email_verified=False,
            approval_status=User.ApprovalStatus.APPROVED,
            moderation_status=User.ModerationStatus.ACTIVE,
            support_account_enabled=True,
            is_active=False,
            **validated_data,
        )


class SupportAccountSerializer(serializers.ModelSerializer):
    organization_id = serializers.IntegerField(read_only=True)
    organization_name = serializers.CharField(
        source="organization.name",
        read_only=True,
    )

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "organization_id",
            "organization_name",
            "email_verified",
            "approval_status",
            "moderation_status",
            "support_account_enabled",
            "is_active",
            "date_joined",
        )
        read_only_fields = fields


class SupportInvitationResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()


class SupportAccountUpdateSerializer(
    StrictInputMixin,
    serializers.ModelSerializer,
):
    first_name = serializers.CharField(
        max_length=150,
        trim_whitespace=True,
        required=False,
    )
    last_name = serializers.CharField(
        max_length=150,
        trim_whitespace=True,
        required=False,
    )

    class Meta:
        model = User
        fields = ("first_name", "last_name")

    def validate_first_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("First name cannot be empty.")
        return value.strip()

    def validate_last_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("Last name cannot be empty.")
        return value.strip()


class SupportSpecializationCreateSerializer(
    StrictInputMixin,
    serializers.Serializer,
):
    ticket_type = serializers.PrimaryKeyRelatedField(
        queryset=TicketType.objects.all()
    )

    def validate_ticket_type(self, ticket_type):
        support_user = self.context["support_user"]
        if ticket_type.organization_id != support_user.organization_id:
            raise serializers.ValidationError(
                "Ticket type must belong to the Support account's organization."
            )
        if SupportSpecialization.objects.filter(
            support_user=support_user,
            ticket_type=ticket_type,
        ).exists():
            raise serializers.ValidationError(
                "This specialization is already assigned."
            )
        return ticket_type


class SupportTicketTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = TicketType
        fields = ("id", "name", "slug", "description", "is_active")
        read_only_fields = fields


class SupportSpecializationSerializer(serializers.ModelSerializer):
    ticket_type = SupportTicketTypeSerializer(read_only=True)

    class Meta:
        model = SupportSpecialization
        fields = ("id", "ticket_type", "created_at")
        read_only_fields = fields

