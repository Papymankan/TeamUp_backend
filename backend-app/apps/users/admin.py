from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.db import transaction

from .admin_permissions import GlobalAdminOnlyAdminMixin
from .forms import UserChangeForm, UserCreationForm
from .models import (
    Interest,
    Major,
    Organization,
    PortfolioItem,
    Profile,
    Skill,
    User,
    OrganizationManagementAction,
    SupportAccountManagementAction,
    UserModerationAction,
    UserInterest,
    UserSkill,
)


@admin.register(Organization)
class OrganizationAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name", "slug", "is_active", "created_at", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = ("is_active", "created_at", "updated_at")


@admin.register(User)
class UserAdmin(GlobalAdminOnlyAdminMixin, DjangoUserAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    list_display = (
        "email",
        "first_name",
        "last_name",
        "role",
        "organization",
        "email_verified",
        "approval_status",
        "moderation_status",
        "is_staff",
        "is_active",
    )
    list_filter = (
        "role",
        "organization",
        "email_verified",
        "approval_status",
        "moderation_status",
        "is_staff",
        "is_superuser",
        "is_active",
        "groups",
    )
    search_fields = ("email", "first_name", "last_name")
    ordering = ("email",)
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal info", {"fields": ("first_name", "last_name")}),
        ("TeamUp role", {"fields": ("role", "organization")}),
        (
            "Registration",
            {
                "fields": (
                    "email_verified",
                    "approval_status",
                    "reviewed_by",
                    "reviewed_at",
                    "rejection_reason",
                    "moderation_status",
                    "suspended_until",
                    "moderation_reason",
                )
            },
        ),
        (
            "Permissions",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "first_name",
                    "last_name",
                    "role",
                    "organization",
                    "password1",
                    "password2",
                ),
            },
        ),
    )
    filter_horizontal = ("groups", "user_permissions")

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        with transaction.atomic():
            previous = User.objects.select_for_update().get(pk=obj.pk)
            obj.token_version = previous.token_version
            super().save_model(request, obj, form, change)
            if (
                previous.moderation_status != User.ModerationStatus.SUSPENDED
                and obj.moderation_status == User.ModerationStatus.SUSPENDED
            ):
                obj.token_version += 1
                User.objects.filter(pk=obj.pk).update(token_version=obj.token_version)


@admin.register(Profile)
class ProfileAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_select_related = ("user", "user__organization")
    list_display = (
        "user",
        "organization_name",
        "major",
        "legacy_major",
        "start_year",
        "graduation_year",
        "is_currently_studying",
        "weekly_available_hours",
    )
    list_filter = ("start_year", "graduation_year", "is_currently_studying")
    search_fields = (
        "user__email",
        "user__organization__name",
        "major__name",
        "legacy_major",
    )

    @admin.display(description="Organization", ordering="user__organization__name")
    def organization_name(self, profile):
        return profile.user.organization.name if profile.user.organization_id else ""


@admin.register(Skill)
class SkillAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name", "created_at")
    search_fields = ("name",)


@admin.register(Interest)
class InterestAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name", "created_at")
    search_fields = ("name",)


@admin.register(Major)
class MajorAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("name",)
    search_fields = ("name",)


@admin.register(UserSkill)
class UserSkillAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("user", "skill", "proficiency_level", "created_at")
    list_filter = ("proficiency_level",)
    search_fields = ("user__email", "skill__name")


@admin.register(UserInterest)
class UserInterestAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("user", "interest", "created_at")
    search_fields = ("user__email", "interest__name")


@admin.register(UserModerationAction)
class UserModerationActionAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "actor",
        "target",
        "organization",
        "action",
        "reason",
        "suspension_until",
        "created_at",
    )
    list_filter = ("action", "organization")
    readonly_fields = (
        "actor",
        "target",
        "organization",
        "action",
        "reason",
        "suspension_until",
        "created_at",
    )


@admin.register(PortfolioItem)
class PortfolioItemAdmin(GlobalAdminOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("title", "profile", "item_type", "created_at", "updated_at")
    list_filter = ("item_type",)
    search_fields = ("title", "profile__user__email")


@admin.register(OrganizationManagementAction)
class OrganizationManagementActionAdmin(
    GlobalAdminOnlyAdminMixin,
    admin.ModelAdmin,
):
    list_display = ("organization", "actor", "action", "created_at")
    list_filter = ("action",)
    readonly_fields = ("actor", "organization", "action", "changes", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return GlobalAdminOnlyAdminMixin.has_view_permission(self, request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SupportAccountManagementAction)
class SupportAccountManagementActionAdmin(
    GlobalAdminOnlyAdminMixin,
    admin.ModelAdmin,
):
    list_display = (
        "support_user",
        "organization",
        "ticket_type",
        "actor",
        "action",
        "created_at",
    )
    list_filter = ("action", "organization")
    readonly_fields = (
        "actor",
        "support_user",
        "organization",
        "ticket_type",
        "action",
        "changes",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return GlobalAdminOnlyAdminMixin.has_view_permission(self, request, obj)

    def has_delete_permission(self, request, obj=None):
        return False
