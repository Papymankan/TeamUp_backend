from django.conf import settings
from django.db import models
from django.db.models import Q


class Notification(models.Model):
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.SET_NULL,
        related_name="notifications",
        null=True,
        blank=True,
    )
    title = models.CharField(max_length=200)
    message = models.CharField(max_length=1000)
    event_type = models.CharField(max_length=64, db_index=True)
    action = models.JSONField(default=dict)
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    dedupe_key = models.CharField(max_length=128, unique=True, null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(
                fields=["recipient", "is_read", "-created_at"],
                name="notify_recipient_read_idx",
            ),
            models.Index(
                fields=["organization", "-created_at"],
                name="notify_org_created_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(is_read=False, read_at__isnull=True)
                | Q(is_read=True, read_at__isnull=False),
                name="notify_read_timestamp_valid",
            ),
        ]

    def __str__(self):
        return f"{self.event_type}: {self.title}"
