from django.conf import settings
from django.db import models
from django.db.models import F, Q


class Invitation(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        DECLINED = "declined", "Declined"

    opportunity = models.ForeignKey(
        "opportunities.Opportunity",
        on_delete=models.CASCADE,
        related_name="invitations",
    )
    inviter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_invitations",
    )
    invitee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="received_invitations",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["opportunity", "invitee"],
                condition=Q(status="pending"),
                name="inv_pending_pair_unique",
            ),
            models.CheckConstraint(
                condition=~Q(inviter=F("invitee")),
                name="inv_no_self_invite",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["pending", "accepted", "declined"]),
                name="inv_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["invitee", "status", "-created_at"],
                name="inv_recipient_status_idx",
            ),
            models.Index(
                fields=["inviter", "-created_at"],
                name="inv_sender_created_idx",
            ),
        ]

    def __str__(self):
        return f"{self.inviter_id} invited {self.invitee_id} to {self.opportunity_id}"
