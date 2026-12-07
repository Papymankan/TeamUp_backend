from django.contrib import admin

from apps.users.admin_permissions import GlobalAdminOnlyAdminMixin

from .models import Opportunity, OpportunityModerationAction


@admin.register(Opportunity)
class OpportunityAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "title",
        "owner",
        "organization",
        "status",
        "moderation_status",
        "created_at",
    )
    list_filter = ("status", "moderation_status", "organization")
    search_fields = ("title", "owner__email", "organization__name")


@admin.register(OpportunityModerationAction)
class OpportunityModerationActionAdmin(
    GlobalAdminOnlyAdminMixin,
    admin.ModelAdmin,
):
    list_display = (
        "actor",
        "target",
        "organization",
        "action",
        "reason",
        "created_at",
    )
    list_filter = ("action", "organization")
    readonly_fields = (
        "actor",
        "target",
        "organization",
        "action",
        "reason",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return GlobalAdminOnlyAdminMixin.has_view_permission(self, request, obj)

    def has_delete_permission(self, request, obj=None):
        return False
