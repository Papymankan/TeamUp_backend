from django.contrib import admin

from apps.users.admin_permissions import GlobalAdminOnlyAdminMixin
from apps.users.organization_isolation import filter_support_tickets_for_user

from .models import (
    SupportSpecialization,
    SupportTicket,
    SupportTicketEvent,
    SupportTicketMessage,
    TicketType,
)


@admin.register(TicketType)
class TicketTypeAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name", "slug", "organization", "is_active", "updated_at")
    list_filter = ("organization", "is_active")
    search_fields = ("name", "slug", "organization__name")
    readonly_fields = ("created_at", "updated_at")


@admin.register(SupportSpecialization)
class SupportSpecializationAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("support_user", "ticket_type", "created_at")
    list_filter = ("ticket_type__organization", "ticket_type")
    search_fields = ("support_user__email", "ticket_type__name")
    readonly_fields = ("created_at",)


@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "subject",
        "organization",
        "created_by",
        "assigned_to",
        "status",
        "priority",
        "updated_at",
    )
    list_filter = ("organization", "status", "ticket_type", "priority")
    search_fields = ("subject", "created_by__email", "organization__name")
    readonly_fields = (
        "organization",
        "created_by",
        "assigned_to",
        "subject",
        "ticket_type",
        "description",
        "priority",
        "status",
        "created_at",
        "updated_at",
        "resolved_at",
        "closed_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return filter_support_tickets_for_user(queryset, request.user)


@admin.register(SupportTicketMessage)
class SupportTicketMessageAdmin(admin.ModelAdmin):
    list_display = ("id", "ticket", "sender", "created_at")
    list_filter = ("created_at",)
    search_fields = ("ticket__subject", "sender__email", "message")
    readonly_fields = ("ticket", "sender", "message", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        visible_tickets = filter_support_tickets_for_user(
            SupportTicket.objects.all(),
            request.user,
        )
        return queryset.filter(ticket_id__in=visible_tickets.values("pk"))


@admin.register(SupportTicketEvent)
class SupportTicketEventAdmin(admin.ModelAdmin):
    list_display = ("id", "ticket", "actor", "event_type", "created_at")
    list_filter = ("event_type", "created_at")
    readonly_fields = ("ticket", "actor", "event_type", "description", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        visible_tickets = filter_support_tickets_for_user(
            SupportTicket.objects.all(),
            request.user,
        )
        return queryset.filter(ticket_id__in=visible_tickets.values("pk"))
