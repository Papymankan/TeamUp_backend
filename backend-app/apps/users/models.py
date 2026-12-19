from decimal import Decimal

from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import BooleanField, Case, Exists, F, OuterRef, Q, Value, When
from django.db.models.functions import Lower
from apps.recommendations.atomic import TrackedSaveMixin


def normalize_name(value):
    return " ".join(value.split())


DEFAULT_ORGANIZATION_SLUG = "organization-1"


class Organization(TrackedSaveMixin, models.Model):
    name = models.CharField(max_length=255, db_index=True)
    slug = models.SlugField(max_length=255, unique=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("slug"),
                name="users_org_slug_case_insensitive_unique",
            )
        ]
        indexes = [
            models.Index(fields=["is_active", "name"], name="users_org_active_name_idx"),
        ]

    def __str__(self):
        return self.name


def get_default_organization():
    organization, _ = Organization.objects.get_or_create(
        slug=DEFAULT_ORGANIZATION_SLUG,
        defaults={"name": "Organization 1"},
    )
    return organization


class UserManager(BaseUserManager):
    use_in_migrations = True

    @staticmethod
    def normalize_email(email):
        return BaseUserManager.normalize_email(email).strip().lower()

    def _create_user(self, email, password, **extra_fields):
        if not email:
            raise ValueError("An email address is required.")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        role = extra_fields.setdefault("role", "member")

        if role == "global_admin":
            extra_fields["organization"] = None
            extra_fields.setdefault("email_verified", True)
            extra_fields.setdefault("approval_status", "approved")
            extra_fields.setdefault("is_active", True)
        elif role == "member":
            if "organization" not in extra_fields:
                extra_fields["organization"] = get_default_organization()
            if extra_fields["organization"] is None:
                raise ValueError("A member must belong to an organization.")
            if "email_verified" not in extra_fields:
                extra_fields["email_verified"] = bool(
                    extra_fields.get("is_active", True)
                )
            if "approval_status" not in extra_fields:
                extra_fields["approval_status"] = "approved"
            if "is_active" not in extra_fields:
                extra_fields["is_active"] = bool(
                    extra_fields["email_verified"]
                    and extra_fields["approval_status"] == "approved"
                )
        elif role == "organization_support":
            if extra_fields.get("organization") is None:
                raise ValueError("Organization support must belong to an organization.")
            extra_fields.setdefault("email_verified", True)
            extra_fields.setdefault("approval_status", "approved")
            extra_fields.setdefault("is_active", True)
        else:
            raise ValueError("Invalid application role.")

        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields["role"] = "global_admin"
        extra_fields["organization"] = None
        extra_fields["email_verified"] = True
        extra_fields["approval_status"] = "approved"
        extra_fields["is_active"] = True

        if extra_fields.get("is_staff") is not True:
            raise ValueError("A superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("A superuser must have is_superuser=True.")

        return self._create_user(email, password, **extra_fields)


class User(TrackedSaveMixin, AbstractUser):
    class Role(models.TextChoices):
        GLOBAL_ADMIN = "global_admin", "Global Admin"
        ORGANIZATION_SUPPORT = "organization_support", "Organization Support"
        MEMBER = "member", "Member"

    class ApprovalStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    class ModerationStatus(models.TextChoices):
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        BANNED = "banned", "Banned"

    username = None
    email = models.EmailField(unique=True)
    role = models.CharField(
        max_length=32,
        choices=Role.choices,
        default=Role.MEMBER,
        db_index=True,
    )
    email_verified = models.BooleanField(default=False)
    approval_status = models.CharField(
        max_length=16,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.PENDING,
        db_index=True,
    )
    moderation_status = models.CharField(
        max_length=16,
        choices=ModerationStatus.choices,
        default=ModerationStatus.ACTIVE,
        db_index=True,
    )
    suspended_until = models.DateTimeField(null=True, blank=True)
    moderation_reason = models.CharField(max_length=500, blank=True)
    token_version = models.PositiveIntegerField(default=0)
    reviewed_by = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="reviewed_registrations",
        null=True,
        blank=True,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=500, blank=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name="users",
        null=True,
        blank=True,
    )
    support_account_enabled = models.BooleanField(default=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    objects = UserManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                name="users_user_email_case_insensitive_unique",
            ),
            models.CheckConstraint(
                condition=Q(
                    Q(("organization__isnull", True), ("role", "global_admin")),
                    Q(
                        Q(("role", "global_admin"), _negated=True),
                        ("organization__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="users_role_organization_valid",
            ),
            models.CheckConstraint(
                condition=Q(
                    Q(
                        ("approval_status", "approved"),
                        ("email_verified", True),
                        ("is_active", True),
                        ("moderation_status", "active"),
                    ),
                    Q(is_active=False),
                    _connector="OR",
                ),
                name="users_registration_activation_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(moderation_status="active", suspended_until__isnull=True)
                    | Q(moderation_status="banned", suspended_until__isnull=True)
                    | Q(moderation_status="suspended", suspended_until__isnull=False)
                ),
                name="users_moderation_state_valid",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(moderation_status="banned")
                    & ~Q(moderation_status="suspended")
                    | Q(is_active=False)
                ),
                name="users_moderation_access_valid",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(role="organization_support")
                    | Q(support_account_enabled=True)
                    | Q(is_active=False)
                ),
                name="users_support_account_activation_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "approval_status"],
                name="users_org_approval_idx",
            ),
        ]

    def clean(self):
        super().clean()
        if self.role == self.Role.GLOBAL_ADMIN and self.organization_id is not None:
            raise ValidationError(
                {"organization": "Global Admin accounts must not belong to an organization."}
            )
        if self.role in (
            self.Role.ORGANIZATION_SUPPORT,
            self.Role.MEMBER,
        ) and self.organization_id is None:
            raise ValidationError(
                {"organization": "This role must belong to an organization."}
            )

    def save(self, *args, **kwargs):
        self.email = UserManager.normalize_email(self.email)
        suspension_expired = self.reconcile_suspension_expiration(save=False)
        self.is_active = self.should_be_active()
        if self.role == self.Role.GLOBAL_ADMIN and self.organization_id is not None:
            raise ValidationError(
                "Global Admin accounts must not belong to an organization."
            )
        if self.role in (
            self.Role.ORGANIZATION_SUPPORT,
            self.Role.MEMBER,
        ) and self.organization_id is None:
            raise ValidationError(
                "Organization Support and Member accounts must belong to an organization."
            )
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            if suspension_expired:
                update_fields.update(
                    {"moderation_status", "suspended_until", "is_active"}
                )
            elif update_fields.intersection(
                {
                    "email_verified",
                    "approval_status",
                    "moderation_status",
                    "suspended_until",
                    "is_active",
                    "support_account_enabled",
                }
            ):
                update_fields.add("is_active")
            if update_fields.intersection({"role", "organization"}):
                update_fields.add("is_active")
            if update_fields.intersection(
                {"moderation_status", "suspended_until"}
            ):
                update_fields.update({"moderation_status", "suspended_until"})
                update_fields.add("is_active")
            kwargs["update_fields"] = update_fields
        super().save(*args, **kwargs)

    def reconcile_suspension_expiration(self, now=None, save=False):
        from django.utils import timezone

        now = now or timezone.now()
        if (
            self.moderation_status == self.ModerationStatus.SUSPENDED
            and self.suspended_until
            and self.suspended_until <= now
        ):
            if not save:
                self.moderation_status = self.ModerationStatus.ACTIVE
                self.suspended_until = None
                return True
            if self.pk is None:
                return False

            organization_is_active = Exists(
                Organization.objects.filter(
                    pk=OuterRef("organization_id"),
                    is_active=True,
                )
            )
            can_reactivate = (
                Q(email_verified=True)
                & Q(approval_status=self.ApprovalStatus.APPROVED)
                & (
                    Q(role=self.Role.GLOBAL_ADMIN)
                    | Q(organization_is_active)
                )
                & (
                    ~Q(role=self.Role.ORGANIZATION_SUPPORT)
                    | Q(support_account_enabled=True)
                )
            )
            using = self._state.db or "default"
            with transaction.atomic(using=using):
                changed = type(self)._default_manager.using(using).filter(
                    pk=self.pk,
                    moderation_status=self.ModerationStatus.SUSPENDED,
                    suspended_until__lte=now,
                ).update(
                    moderation_status=self.ModerationStatus.ACTIVE,
                    suspended_until=None,
                    is_active=Case(
                        When(can_reactivate, then=Value(True)),
                        default=Value(False),
                        output_field=BooleanField(),
                    ),
                )
                if changed:
                    from apps.recommendations.services.change_tracking import (
                        mark_organization_recommendations_dirty,
                        mark_user_dirty,
                    )

                    mark_user_dirty(self.pk, using=using)
                    organization_id = (
                        type(self)._default_manager.using(using)
                        .filter(pk=self.pk)
                        .values_list("organization_id", flat=True)
                        .first()
                    )
                    mark_organization_recommendations_dirty(organization_id, using)
            self.refresh_from_db(
                fields=[
                    "moderation_status",
                    "suspended_until",
                    "email_verified",
                    "approval_status",
                    "is_active",
                    "support_account_enabled",
                    "organization",
                    "role",
                ]
            )
            return bool(changed)
        return False

    def moderation_allows_access(self, now=None):
        from django.utils import timezone

        now = now or timezone.now()
        if self.moderation_status == self.ModerationStatus.BANNED:
            return False
        if self.moderation_status == self.ModerationStatus.SUSPENDED:
            return bool(
                self.suspended_until
                and self.suspended_until <= now
            )
        return True

    def should_be_active(self):
        organization_is_active = self.role == self.Role.GLOBAL_ADMIN or (
            self.organization_id is not None
            and Organization.objects.filter(
                pk=self.organization_id,
                is_active=True,
            ).exists()
        )
        return bool(
            self.email_verified
            and self.approval_status == self.ApprovalStatus.APPROVED
            and self.moderation_allows_access()
            and organization_is_active
            and (
                self.role != self.Role.ORGANIZATION_SUPPORT
                or self.support_account_enabled
            )
        )

    def __str__(self):
        return self.email


class OrganizationManagementAction(models.Model):
    class Action(models.TextChoices):
        CREATED = "created", "Created"
        UPDATED = "updated", "Updated"
        ACTIVATED = "activated", "Activated"
        DEACTIVATED = "deactivated", "Deactivated"

    actor = models.ForeignKey(
        "users.User",
        on_delete=models.PROTECT,
        related_name="organization_management_actions",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name="management_actions",
    )
    action = models.CharField(max_length=16, choices=Action.choices)
    changes = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class SupportAccountManagementAction(models.Model):
    class Action(models.TextChoices):
        CREATED = "created", "Created"
        UPDATED = "updated", "Updated"
        ACTIVATED = "activated", "Activated"
        DEACTIVATED = "deactivated", "Deactivated"
        INVITATION_RESENT = "invitation_resent", "Invitation resent"
        SPECIALIZATION_ASSIGNED = "specialization_assigned", "Specialization assigned"
        SPECIALIZATION_REMOVED = "specialization_removed", "Specialization removed"

    actor = models.ForeignKey(
        "users.User",
        on_delete=models.PROTECT,
        related_name="support_account_management_actions",
    )
    support_user = models.ForeignKey(
        "users.User",
        on_delete=models.PROTECT,
        related_name="management_actions",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name="support_management_actions",
    )
    ticket_type = models.ForeignKey(
        "support.TicketType",
        on_delete=models.PROTECT,
        related_name="management_actions",
        null=True,
        blank=True,
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    changes = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class SupportAccountInvitation(models.Model):
    support_user = models.OneToOneField(
        "users.User",
        on_delete = models.CASCADE,
        related_name="support_invitation",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)


class UserModerationAction(models.Model):
    class Action(models.TextChoices):
        SUSPEND = "suspend", "Suspend"
        UNSUSPEND = "unsuspend", "Unsuspend"
        BAN = "ban", "Ban"
        UNBAN = "unban", "Unban"

    actor = models.ForeignKey(
        "users.User",
        on_delete=models.PROTECT,
        related_name="performed_user_moderation_actions",
        null=True,
        blank=True,
    )
    target = models.ForeignKey(
        "users.User",
        on_delete=models.PROTECT,
        related_name="user_moderation_actions",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name="user_moderation_actions",
        null=True,
        blank=True,
    )
    action = models.CharField(max_length=16, choices=Action.choices)
    reason = models.CharField(max_length=500)
    suspension_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Major(TrackedSaveMixin, models.Model):
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="users_major_name_case_insensitive_unique",
            )
        ]
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.name = normalize_name(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Profile(TrackedSaveMixin, models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    headline = models.CharField(max_length=220, blank=True)
    bio = models.TextField(blank=True)
    github_url = models.URLField(blank=True)
    linkedin_url = models.URLField(blank=True)
    legacy_major = models.CharField(max_length=255, blank=True)
    major = models.ForeignKey(
        Major,
        on_delete=models.PROTECT,
        related_name="profiles",
        null=True,
        blank=True,
    )
    study_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )
    start_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )
    graduation_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
    )
    is_currently_studying = models.BooleanField(default=False)
    weekly_available_hours = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        default=None,
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("168.00")),
        ],
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(weekly_available_hours__gte=Decimal("0.00"))
                & Q(weekly_available_hours__lte=Decimal("168.00")),
                name="users_profile_weekly_hours_range",
            ),
            models.CheckConstraint(
                condition=Q(study_year__isnull=True) | Q(study_year__gte=1),
                name="users_profile_study_year_positive",
            ),
            models.CheckConstraint(
                condition=Q(graduation_year__isnull=True)
                | Q(graduation_year__gte=1),
                name="users_profile_graduation_year_positive",
            ),
            models.CheckConstraint(
                condition=Q(start_year__isnull=True) | Q(start_year__gte=1),
                name="users_profile_start_year_positive",
            ),
            models.CheckConstraint(
                condition=Q(start_year__isnull=True)
                | Q(graduation_year__isnull=True)
                | Q(graduation_year__gte=F("start_year")),
                name="users_profile_graduation_not_before_start",
            ),
        ]

    def __str__(self):
        return f"{self.user.email}'s profile"


class Skill(TrackedSaveMixin, models.Model):
    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="users_skill_name_case_insensitive_unique",
            )
        ]
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.name = normalize_name(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Interest(TrackedSaveMixin, models.Model):
    name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="users_interest_name_case_insensitive_unique",
            )
        ]
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.name = normalize_name(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class UserSkill(TrackedSaveMixin, models.Model):
    class Proficiency(models.TextChoices):
        BEGINNER = "beginner", "Beginner"
        INTERMEDIATE = "intermediate", "Intermediate"
        ADVANCED = "advanced", "Advanced"
        EXPERT = "expert", "Expert"

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="user_skills",
    )
    skill = models.ForeignKey(
        Skill,
        on_delete=models.CASCADE,
        related_name="user_skills",
    )
    proficiency_level = models.CharField(
        max_length=12,
        choices=Proficiency.choices,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "skill"],
                name="users_user_skill_unique",
            )
        ]

    def __str__(self):
        return f"{self.user.email} - {self.skill.name}"


class UserInterest(TrackedSaveMixin, models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="user_interests",
    )
    interest = models.ForeignKey(
        Interest,
        on_delete=models.CASCADE,
        related_name="user_interests",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "interest"],
                name="users_user_interest_unique",
            )
        ]

    def __str__(self):
        return f"{self.user.email} - {self.interest.name}"


class PortfolioItem(TrackedSaveMixin, models.Model):
    class ItemType(models.TextChoices):
        PROJECT = "project", "Project"
        ARTICLE = "article", "Article"
        TEACHING_ASSISTANT = "teaching_assistant", "Teaching Assistant"
        WORK_EXPERIENCE = "work_experience", "Work Experience"
        LABORATORY_ACTIVITY = "laboratory_activity", "Laboratory Activity"
        OTHER = "other", "Other"

    profile = models.ForeignKey(
        Profile,
        on_delete=models.CASCADE,
        related_name="portfolio_items",
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    url = models.URLField(blank=True)
    item_type = models.CharField(
        max_length=20,
        choices=ItemType.choices,
        default=ItemType.PROJECT,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.title
