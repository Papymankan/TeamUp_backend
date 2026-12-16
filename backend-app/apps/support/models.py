from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


class TicketType(models.Model):
    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.PROTECT,
        related_name="support_ticket_types",
    )
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=120)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "slug"],
                name="spt_type_org_slug_unique",
            ),
            models.CheckConstraint(
                condition=~Q(name=""),
                name="spt_type_name_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(slug=""),
                name="spt_type_slug_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "is_active", "name"],
                name="spt_type_org_active_idx",
            ),
        ]

    def clean(self):
        if not self.name or not self.name.strip():
            raise ValidationError({"name": "Ticket type name cannot be empty."})
        if not self.slug or not self.slug.strip():
            raise ValidationError({"slug": "Ticket type slug cannot be empty."})
        self.name = self.name.strip()
        self.slug = self.slug.strip()

    def __str__(self):
        return f"{self.organization_id}: {self.name}"


class SupportSpecialization(models.Model):
    support_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="support_specializations",
    )
    ticket_type = models.ForeignKey(
        TicketType,
        on_delete=models.PROTECT,
        related_name="support_specializations",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["support_user_id", "ticket_type_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["support_user", "ticket_type"],
                name="spt_user_type_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["ticket_type", "support_user"],
                name="spt_type_support_user_idx",
            ),
        ]

    def clean(self):
        if not self.support_user_id or not self.ticket_type_id:
            return
        errors = {}
        support_user = self.support_user
        ticket_type = self.ticket_type
        if support_user.role != "organization_support":
            errors["support_user"] = (
                "Only Organization Support users can receive specializations."
            )
        if support_user.organization_id != ticket_type.organization_id:
            errors["ticket_type"] = (
                "Support users can only specialize in ticket types from their organization."
            )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.support_user_id}: {self.ticket_type}"


class SupportTicket(models.Model):
    class Priority(models.TextChoices):
        NORMAL = "normal", "Normal"
        HIGH = "high", "High"
        URGENT = "urgent", "Urgent"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        IN_PROGRESS = "in_progress", "In progress"
        WAITING_FOR_USER = "waiting_for_user", "Waiting for user"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.PROTECT,
        related_name="support_tickets",
    )
    ticket_type = models.ForeignKey(
        TicketType,
        on_delete=models.PROTECT,
        related_name="tickets",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="support_tickets",
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="assigned_support_tickets",
        null=True,
        blank=True,
    )
    subject = models.CharField(max_length=200)
    description = models.TextField()
    priority = models.CharField(
        max_length=8,
        choices=Priority.choices,
        default=Priority.NORMAL,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        indexes = [
            models.Index(
                fields=["organization", "status", "-updated_at"],
                name="spt_org_status_updated_idx",
            ),
            models.Index(
                fields=["organization", "assigned_to", "status"],
                name="spt_org_assigned_status_idx",
            ),
            models.Index(
                fields=["created_by", "-updated_at"],
                name="spt_creator_updated_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(priority__in=("normal", "high", "urgent")),
                name="spt_ticket_priority_valid",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=(
                        "open",
                        "in_progress",
                        "waiting_for_user",
                        "resolved",
                        "closed",
                    )
                ),
                name="spt_ticket_status_valid",
            ),
            models.CheckConstraint(
                condition=~Q(subject=""),
                name="spt_ticket_subject_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(description=""),
                name="spt_ticket_description_nonempty",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="closed", closed_at__isnull=False)
                    | (~Q(status="closed") & Q(closed_at__isnull=True))
                ),
                name="spt_ticket_closed_time_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="resolved", resolved_at__isnull=False)
                    | Q(status="closed")
                    | (
                        ~Q(status__in=("resolved", "closed"))
                        & Q(resolved_at__isnull=True)
                    )
                ),
                name="spt_ticket_resolved_time_valid",
            ),
        ]

    def clean(self):
        errors = {}
        if self.created_by_id and self.organization_id:
            creator = self.created_by
            if creator.role != "member":
                errors["created_by"] = "Only Members can create support tickets."
            elif creator.organization_id != self.organization_id:
                errors["organization"] = (
                    "Ticket organization must match the creator's organization."
                )
        if self.ticket_type_id and self.organization_id:
            if self.ticket_type.organization_id != self.organization_id:
                errors["ticket_type"] = (
                    "Ticket type must belong to the ticket's organization."
                )
        if self.assigned_to_id:
            assignee = self.assigned_to
            if (
                assignee.role != "organization_support"
                or assignee.organization_id != self.organization_id
                or not assignee.is_active
                or not assignee.email_verified
                or assignee.approval_status != "approved"
                or assignee.moderation_status != "active"
                or not SupportSpecialization.objects.filter(
                    support_user_id=assignee.pk,
                    ticket_type_id=self.ticket_type_id,
                ).exists()
            ):
                errors["assigned_to"] = (
                    "Tickets can only be assigned to eligible Support specialized in this ticket type."
                )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"#{self.pk} {self.subject}"


class SupportTicketMessage(models.Model):
    ticket = models.ForeignKey(
        SupportTicket,
        on_delete=models.PROTECT,
        related_name="messages",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="support_ticket_messages",
    )
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(
                fields=["ticket", "created_at"],
                name="spt_message_ticket_time_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(message=""),
                name="spt_message_nonempty",
            ),
        ]

    def clean(self):
        if not self.ticket_id or not self.sender_id:
            return
        sender = self.sender
        if sender.role == "member":
            allowed = sender.pk == self.ticket.created_by_id
        elif sender.role == "organization_support":
            allowed = sender.organization_id == self.ticket.organization_id
        else:
            allowed = sender.role == "global_admin"
        if not allowed:
            raise ValidationError(
                {"sender": "Sender is not authorized for this ticket."}
            )

    def __str__(self):
        return f"Message #{self.pk} for ticket #{self.ticket_id}"


class SupportTicketEvent(models.Model):
    class EventType(models.TextChoices):
        CREATED = "created", "Created"
        ASSIGNED = "assigned", "Assigned"
        UNASSIGNED = "unassigned", "Unassigned"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"
        REOPENED = "reopened", "Reopened"

    ticket = models.ForeignKey(
        SupportTicket,
        on_delete=models.PROTECT,
        related_name="events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="support_ticket_events",
        null=True,
        blank=True,
    )
    event_type = models.CharField(max_length=16, choices=EventType.choices)
    description = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(
                fields=["ticket", "created_at"],
                name="spt_event_ticket_time_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    event_type__in=(
                        "created",
                        "assigned",
                        "unassigned",
                        "resolved",
                        "closed",
                        "reopened",
                    )
                ),
                name="spt_event_type_valid",
            ),
            models.CheckConstraint(
                condition=~Q(description=""),
                name="spt_event_description_nonempty",
            ),
        ]

    def __str__(self):
        return f"{self.get_event_type_display()} for ticket #{self.ticket_id}"
