from rest_framework import serializers

from apps.opportunities.models import Opportunity
from apps.opportunities.serializers import (
    OpportunityInterestSerializer,
    OpportunityOwnerSerializer,
    OpportunitySkillSerializer,
)
from apps.recommendations.models import Recommendation
from apps.users.models import User


class RecommendedOpportunitySerializer(serializers.ModelSerializer):
    owner = OpportunityOwnerSerializer(read_only=True)
    skills = OpportunitySkillSerializer(many=True, read_only=True)
    interests = OpportunityInterestSerializer(many=True, read_only=True)

    class Meta:
        model = Opportunity
        fields = (
            "id",
            "title",
            "category",
            "weekly_time_commitment_hours",
            "skills",
            "interests",
            "owner",
        )
        read_only_fields = fields


class RecommendedUserSerializer(serializers.ModelSerializer):
    headline = serializers.CharField(source="profile.headline", read_only=True)
    major = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    interests = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "first_name",
            "last_name",
            "headline",
            "major",
            "skills",
            "interests",
        )
        read_only_fields = fields

    def get_major(self, user):
        major = user.profile.major
        return major.name if major is not None else None

    def get_skills(self, user):
        return [user_skill.skill.name for user_skill in user.user_skills.all()]

    def get_interests(self, user):
        return [user_interest.interest.name for user_interest in user.user_interests.all()]


class UserOpportunityRecommendationSerializer(serializers.ModelSerializer):
    rank = serializers.IntegerField(source="user_rank", read_only=True)
    opportunity = RecommendedOpportunitySerializer(read_only=True)

    class Meta:
        model = Recommendation
        fields = ("rank", "opportunity")
        read_only_fields = fields


class OpportunityUserRecommendationSerializer(serializers.ModelSerializer):
    rank = serializers.IntegerField(source="opportunity_rank", read_only=True)
    user = RecommendedUserSerializer(read_only=True)
    relationship = serializers.SerializerMethodField()

    def get_relationship(self, recommendation):
        invitation_status = recommendation.relationship_invitation_status
        application_id = recommendation.relationship_application_id
        if invitation_status == "accepted" and application_id:
            relationship_status = "invitation_accepted"
        elif application_id:
            relationship_status = "already_applied"
        elif invitation_status:
            relationship_status = f"invitation_{invitation_status}"
        else:
            relationship_status = "not_invited"
        return {
            "status": relationship_status,
            "invitation_id": recommendation.relationship_invitation_id,
            "invitation_status": invitation_status,
            "application_id": application_id,
            "application_status": recommendation.relationship_application_status,
        }

    class Meta:
        model = Recommendation
        fields = ("rank", "user", "relationship")
        read_only_fields = fields
