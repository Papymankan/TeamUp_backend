from django.conf import settings
from django.db import models
from django.db.models import Q
from pgvector.django import VectorField


class UserEmbedding(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="embedding"
    )
    embedding = VectorField(dimensions=1024)
    model_name = models.CharField(max_length=255)
    model_version = models.CharField(max_length=255)
    source_hash = models.CharField(max_length=128)
    generated_at = models.DateTimeField()


class OpportunityEmbedding(models.Model):
    opportunity = models.OneToOneField(
        "opportunities.Opportunity", on_delete=models.CASCADE, related_name="embedding"
    )
    embedding = VectorField(dimensions=1024)
    model_name = models.CharField(max_length=255)
    model_version = models.CharField(max_length=255)
    source_hash = models.CharField(max_length=128)
    generated_at = models.DateTimeField()


class RecommendationGeneration(models.Model):
    class Status(models.TextChoices):
        BUILDING = "building", "Building"
        ACTIVE = "active", "Active"
        SUPERSEDED = "superseded", "Superseded"
        FAILED = "failed", "Failed"

    organization = models.ForeignKey(
        "users.Organization", on_delete=models.PROTECT, related_name="recommendation_generations"
    )
    model_name = models.CharField(max_length=255)
    model_version = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.BUILDING)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(status="active"),
                name="rec_one_active_gen_per_org",
            ),
        ]


class Recommendation(models.Model):
    generation = models.ForeignKey(
        RecommendationGeneration, on_delete=models.CASCADE, related_name="recommendations"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recommendations"
    )
    opportunity = models.ForeignKey(
        "opportunities.Opportunity", on_delete=models.CASCADE, related_name="recommendations"
    )
    similarity_score = models.FloatField()
    user_rank = models.PositiveIntegerField(null=True, blank=True)
    opportunity_rank = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["generation", "user", "opportunity"], name="rec_generation_user_opp_uniq"
            ),
            models.CheckConstraint(
                condition=Q(user_rank__isnull=True) | Q(user_rank__gte=1),
                name="rec_user_rank_positive",
            ),
            models.CheckConstraint(
                condition=Q(opportunity_rank__isnull=True) | Q(opportunity_rank__gte=1),
                name="rec_opp_rank_positive",
            ),
            models.UniqueConstraint(
                fields=["generation", "user", "user_rank"], name="rec_user_rank_unique"
            ),
            models.UniqueConstraint(
                fields=["generation", "opportunity", "opportunity_rank"],
                name="rec_opp_rank_unique",
            ),
        ]


class OrganizationRecommendationState(models.Model):
    organization = models.OneToOneField(
        "users.Organization", on_delete=models.CASCADE, related_name="recommendation_state"
    )
    active_generation = models.ForeignKey(
        RecommendationGeneration,
        on_delete=models.SET_NULL,
        related_name="active_for_states",
        null=True,
        blank=True,
    )
    recommendation_revision = models.PositiveBigIntegerField(default=0)
    processed_revision = models.PositiveBigIntegerField(default=0)


class UserRecommendationState(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recommendation_state"
    )
    embedding_needs_regeneration = models.BooleanField(default=True)
    recommendations_need_recalculation = models.BooleanField(default=True)
    source_revision = models.PositiveBigIntegerField(default=0)


class OpportunityRecommendationState(models.Model):
    opportunity = models.OneToOneField(
        "opportunities.Opportunity", on_delete=models.CASCADE, related_name="recommendation_state"
    )
    embedding_needs_regeneration = models.BooleanField(default=True)
    recommendations_need_recalculation = models.BooleanField(default=True)
    source_revision = models.PositiveBigIntegerField(default=0)
