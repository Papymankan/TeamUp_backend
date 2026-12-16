from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from apps.users.models import PortfolioItem
from apps.recommendations.atomic import TrackedSaveMixin


class Opportunity(TrackedSaveMixin, models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        CLOSED = "closed", "Closed"

    class ModerationStatus(models.TextChoices):
        NORMAL = "normal", "Normal"
        SUSPENDED = "suspended", "Suspended"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="opportunities",
    )
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.PROTECT,
        related_name="opportunities",
    )
    title = models.CharField(max_length=200)
    description = models.TextField(
        blank=True,
        help_text=(
            "HTML is stored as-is. API endpoints must sanitize allowed tags, "
            "attributes, and links before accepting or rendering this content."
        ),
    )
    category = models.CharField(
        max_length=20,
        choices=PortfolioItem.ItemType.choices,
    )
    weekly_time_commitment_hours = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    status = models.CharField(
        max_length=9,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    moderation_status = models.CharField(
        max_length=16,
        choices=ModerationStatus.choices,
        default=ModerationStatus.NORMAL,
        db_index=True,
    )
    moderation_reason = models.CharField(max_length=500, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    pre_moderation_status = models.CharField(
        max_length=9,
        choices=Status.choices,
        null=True,
        blank=True,
    )
    skills = models.ManyToManyField(
        "users.Skill",
        related_name="opportunities",
        blank=True,
    )
    interests = models.ManyToManyField(
        "users.Interest",
        related_name="opportunities",
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(weekly_time_commitment_hours__gte=Decimal("0.00")),
                name="opp_weekly_hours_nonnegative",
            )
        ]

    def save(self, *args, **kwargs):
        if not getattr(self, "organization_id", None) and getattr(self, "owner_id", None):
            self.organization_id = self.owner.organization_id
        if not getattr(self, "organization_id", None):
            raise ValueError(
                "برای ایجاد فرصت، صاحب فرصت باید به یک سازمان متصل باشد."
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title


class Bookmark(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="opportunity_bookmarks",
    )
    opportunity = models.ForeignKey(
        Opportunity,
        on_delete=models.CASCADE,
        related_name="bookmarks",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "opportunity"],
                name="opp_bookmark_user_opportunity_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "-created_at"],
                name="opp_bookmark_user_created_idx",
            ),
        ]


class OpportunityModerationAction(models.Model):
    class Action(models.TextChoices):
        SUSPEND = "suspend", "Suspend"
        RESTORE = "restore", "Restore"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="performed_opportunity_moderation_actions",
    )
    target = models.ForeignKey(
        Opportunity,
        on_delete=models.PROTECT,
        related_name="moderation_actions",
    )
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.PROTECT,
        related_name="opportunity_moderation_actions",
    )
    action = models.CharField(max_length=16, choices=Action.choices)
    reason = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
