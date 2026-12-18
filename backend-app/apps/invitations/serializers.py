from rest_framework import serializers

from apps.opportunities.models import Opportunity
from apps.users.models import User

from .models import Invitation


class InvitationCreateSerializer(serializers.Serializer):
    opportunity_id = serializers.IntegerField(min_value=1)
    invitee_id = serializers.IntegerField(min_value=1)


class InvitationOpportunitySerializer(serializers.ModelSerializer):
    class Meta:
        model = Opportunity
        fields = ("id", "title")


class InvitationParticipantSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("id", "first_name", "last_name")


class InvitationSerializer(serializers.ModelSerializer):
    opportunity = InvitationOpportunitySerializer(read_only=True)
    inviter = InvitationParticipantSerializer(read_only=True)
    invitee = InvitationParticipantSerializer(read_only=True)

    class Meta:
        model = Invitation
        fields = (
            "id",
            "opportunity",
            "inviter",
            "invitee",
            "status",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class InvitationApplicationSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    status = serializers.CharField(read_only=True)


class InvitationAcceptanceSerializer(serializers.Serializer):
    invitation = InvitationSerializer(read_only=True)
    application = InvitationApplicationSerializer(read_only=True)
