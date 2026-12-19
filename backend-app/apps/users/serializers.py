from binascii import Error as BinasciiError
from decimal import Decimal

from django.contrib.auth import authenticate, get_user_model, password_validation
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken, TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.exceptions import AuthenticationFailed

from .models import (
    Interest,
    Major,
    Organization,
    PortfolioItem,
    Profile,
    Skill,
    User,
    UserModerationAction,
    UserInterest,
    UserSkill,
    normalize_name,
)


def normalize_email(email):
    return User.objects.normalize_email(email)


MAX_USER_SKILLS = 10
MAX_USER_INTERESTS = 3


class AccountBanned(APIException):
    status_code = 400
    default_detail = {"code": "account_banned", "detail": "حساب شما مسدود شده است. برای پیگیری با پشتیبانی تماس بگیرید."}


class AccountUnavailable(APIException):
    status_code = 400


class StrictInputMixin:
    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown_fields = set(data) - set(self.fields)
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: "ارسال این فیلد مجاز نیست."
                        for field in sorted(unknown_fields)
                    }
                )
        return super().to_internal_value(data)


class AccountSerializer(StrictInputMixin, serializers.ModelSerializer):
    email = serializers.EmailField()

    class Meta:
        model = User
        fields = ("id", "email", "first_name", "last_name", "date_joined")
        read_only_fields = ("id", "date_joined")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "email" in attrs:
            email = normalize_email(attrs["email"])
            if User.objects.filter(email__iexact=email).exclude(
                pk=self.instance.pk
            ).exists():
                raise serializers.ValidationError(
                    {"email": "کاربری با این ایمیل قبلاً ثبت‌نام کرده است."}
                )
            attrs["email"] = email
        return attrs

    def update(self, instance, validated_data):
        email = validated_data.get("email")
        try:
            with transaction.atomic():
                for field, value in validated_data.items():
                    setattr(instance, field, value)
                instance.save(update_fields=validated_data.keys())
                return instance
        except IntegrityError as error:
            if email and User.objects.filter(email__iexact=email).exclude(
                pk=instance.pk
            ).exists():
                raise serializers.ValidationError(
                    {"email": "کاربری با این ایمیل قبلاً ثبت‌نام کرده است."}
                ) from error
            raise


class RegistrationSerializer(StrictInputMixin, serializers.ModelSerializer):
    email = serializers.EmailField()
    password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        style={"input_type": "password"},
    )
    first_name = serializers.CharField(required=True, allow_blank=False)
    last_name = serializers.CharField(required=True, allow_blank=False)
    organization = serializers.PrimaryKeyRelatedField(
        queryset=Organization.objects.filter(is_active=True),
        error_messages={
            "does_not_exist": "سازمان انتخاب‌شده معتبر نیست.",
            "incorrect_type": "شناسه سازمان معتبر نیست.",
        },
    )

    class Meta:
        model = User
        fields = (
            "email",
            "password",
            "first_name",
            "last_name",
            "organization",
        )

    def validate_email(self, value):
        email = normalize_email(value)
        if User.objects.filter(email__iexact=email, is_active=True).exists():
            raise serializers.ValidationError(
                "کاربری با این ایمیل قبلاً ثبت‌نام کرده است."
            )
        return email

    def validate(self, attrs):
        user = User(
            email=attrs["email"],
            first_name=attrs["first_name"],
            last_name=attrs["last_name"],
        )
        try:
            password_validation.validate_password(attrs["password"], user=user)
        except DjangoValidationError as error:
            raise serializers.ValidationError({"password": error.messages}) from error
        return attrs

    def create(self, validated_data):
        password = validated_data.pop("password")
        try:
            with transaction.atomic():
                organization = Organization.objects.select_for_update().get(
                    pk=validated_data["organization"].pk
                )
                if not organization.is_active:
                    raise serializers.ValidationError(
                        {"organization": "سازمان انتخاب‌شده غیرفعال است."}
                    )
                validated_data["organization"] = organization
                return User.objects.create_user(
                    password=password,
                    is_active=False,
                    email_verified=False,
                    approval_status=User.ApprovalStatus.PENDING,
                    role=User.Role.MEMBER,
                    **validated_data,
                )
        except IntegrityError as error:
            if User.objects.filter(email__iexact=validated_data["email"]).exists():
                raise serializers.ValidationError(
                    {"email": "کاربری با این ایمیل قبلاً ثبت‌نام کرده است."}
                ) from error
            raise


class LoginSerializer(StrictInputMixin, serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        style={"input_type": "password"},
    )

    def validate(self, attrs):
        email = normalize_email(attrs["email"])
        user = User.objects.filter(email__iexact=email).first()
        if user is not None:
            user.reconcile_suspension_expiration(save=True)
            if user.check_password(attrs["password"]):
                if user.moderation_status == User.ModerationStatus.BANNED:
                    raise AccountBanned()
                if user.moderation_status == User.ModerationStatus.SUSPENDED:
                    raise AccountUnavailable({
                        "code": "account_suspended",
                        "detail": "حساب شما موقتاً تعلیق شده است.",
                        "suspended_until": user.suspended_until.isoformat() if user.suspended_until else None,
                    })
                if user.approval_status == User.ApprovalStatus.REJECTED:
                    raise AccountUnavailable({"code": "registration_rejected", "detail": "درخواست ثبت‌نام شما رد شده است."})
                if not user.email_verified:
                    raise AccountUnavailable({"code": "email_not_verified", "detail": "نشانی ایمیل خود را تأیید کنید."})
                if user.approval_status == User.ApprovalStatus.PENDING:
                    raise AccountUnavailable({"code": "approval_pending", "detail": "حساب شما در انتظار تأیید پشتیبانی سازمان است."})
                if not user.is_active or not user.should_be_active():
                    raise AccountUnavailable({"code": "account_inactive", "detail": "حساب شما در حال حاضر غیرفعال است."})

        user = authenticate(
            request=self.context.get("request"),
            username=email,
            password=attrs["password"],
        )
        if user is None:
            raise serializers.ValidationError("ایمیل یا رمز عبور نادرست است.")
        attrs["user"] = user
        return attrs


class LogoutSerializer(StrictInputMixin, serializers.Serializer):
    refresh = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_refresh(self, value):
        try:
            token = RefreshToken(value)
        except TokenError as error:
            raise serializers.ValidationError(
                "توکن نوسازی نامعتبر یا منقضی شده است."
            ) from error

        request_user = self.context["request"].user
        token_user_id = token.get(api_settings.USER_ID_CLAIM)
        if token_user_id is None or str(token_user_id) != str(request_user.pk):
            raise serializers.ValidationError("توکن نوسازی نامعتبر یا منقضی شده است.")
        return token


class PasswordResetRequestSerializer(StrictInputMixin, serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return normalize_email(value)


class EmailVerificationTokenSerializer(StrictInputMixin, serializers.Serializer):
    token = serializers.CharField(trim_whitespace=False)


class EmailVerificationResendSerializer(StrictInputMixin, serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return normalize_email(value)


class SupportInvitationSetPasswordSerializer(
    StrictInputMixin,
    serializers.Serializer,
):
    token = serializers.CharField(
        max_length=128,
        trim_whitespace=False,
        write_only=True,
    )
    password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        style={"input_type": "password"},
    )
    password_confirmation = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        style={"input_type": "password"},
    )

    def validate(self, attrs):
        if attrs["password"] != attrs["password_confirmation"]:
            raise serializers.ValidationError(
                {"password_confirmation": "Passwords do not match."}
            )
        return attrs


class PasswordResetConfirmSerializer(StrictInputMixin, serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        style={"input_type": "password"},
    )

    def validate(self, attrs):
        try:
            user_id = force_str(urlsafe_base64_decode(attrs["uid"]))
            user = get_user_model()._default_manager.get(pk=user_id)
        except (
            BinasciiError,
            DjangoValidationError,
            TypeError,
            ValueError,
            OverflowError,
            UnicodeDecodeError,
            get_user_model().DoesNotExist,
        ) as error:
            raise serializers.ValidationError(
                {"token": "لینک بازنشانی رمز عبور نامعتبر یا منقضی شده است."}
            ) from error

        if not default_token_generator.check_token(user, attrs["token"]):
            raise serializers.ValidationError(
                {"token": "لینک بازنشانی رمز عبور نامعتبر یا منقضی شده است."}
            )

        try:
            password_validation.validate_password(attrs["new_password"], user=user)
        except DjangoValidationError as error:
            raise serializers.ValidationError(
                {"new_password": error.messages}
            ) from error

        attrs["user"] = user
        return attrs

    def save(self, **kwargs):
        user = self.validated_data["user"]
        user.set_password(self.validated_data["new_password"])
        user.save(update_fields=("password",))
        return user


class ProfileSerializer(StrictInputMixin, serializers.ModelSerializer):
    major = serializers.SlugRelatedField(
        slug_field="name",
        queryset=Major.objects.all(),
        required=False,
        allow_null=True,
        error_messages={
            "does_not_exist": "رشته تحصیلی انتخاب‌شده معتبر نیست.",
            "invalid": "نام رشته تحصیلی معتبر نیست.",
        },
    )
    start_year = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
    )
    graduation_year = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
    )
    weekly_available_hours = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.00"),
        max_value=Decimal("168.00"),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Profile
        fields = (
            "headline",
            "bio",
            "github_url",
            "linkedin_url",
            "major",
            "start_year",
            "graduation_year",
            "is_currently_studying",
            "weekly_available_hours",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("created_at", "updated_at")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        start_year = attrs.get(
            "start_year",
            getattr(self.instance, "start_year", None),
        )
        graduation_year = attrs.get(
            "graduation_year",
            getattr(self.instance, "graduation_year", None),
        )
        if (
            start_year is not None
            and graduation_year is not None
            and graduation_year < start_year
        ):
            raise serializers.ValidationError(
                {"graduation_year": "سال پایان تحصیل نمی‌تواند قبل از سال شروع تحصیل باشد."}
            )
        return attrs


class SkillSerializer(serializers.ModelSerializer):
    class Meta:
        model = Skill
        fields = ("id", "name", "created_at")
        read_only_fields = ("id", "created_at")


class UserSkillSerializer(serializers.ModelSerializer):
    skill = SkillSerializer(read_only=True)
    name = serializers.CharField(write_only=True)
    proficiency_level = serializers.ChoiceField(
        choices=UserSkill.Proficiency.choices,
        required=False,
        allow_blank=True,
    )

    class Meta:
        model = UserSkill
        fields = ("id", "skill", "name", "proficiency_level", "created_at")
        read_only_fields = ("id", "skill", "created_at")

    def validate_name(self, value):
        value = normalize_name(value)
        if not value:
            raise serializers.ValidationError("وارد کردن نام مهارت الزامی است.")
        return value

    def create(self, validated_data):
        request = self.context["request"]
        name = validated_data.pop("name")
        normalized_name = normalize_name(name)
        with transaction.atomic():
            User.objects.select_for_update().get(pk=request.user.pk)
            skill = Skill.objects.filter(name__iexact=normalized_name).first()
            if skill is None:
                raise serializers.ValidationError(
                    {"name": "لطفاً یک مهارت را از فهرست مهارت‌های موجود انتخاب کنید."}
                )

            user_skill = UserSkill.objects.filter(
                user=request.user,
                skill=skill,
            ).first()
            created = user_skill is None
            if created:
                if UserSkill.objects.filter(user=request.user).count() >= MAX_USER_SKILLS:
                    raise serializers.ValidationError(
                        {"name": "حداکثر می‌توانید ۱۰ مهارت به پروفایل خود اضافه کنید."}
                    )
                user_skill = UserSkill.objects.create(
                    user=request.user,
                    skill=skill,
                    proficiency_level=validated_data.get("proficiency_level", ""),
                )
            elif "proficiency_level" in validated_data:
                user_skill.proficiency_level = validated_data["proficiency_level"]
                user_skill.save(update_fields=["proficiency_level"])
        self.created = created
        return user_skill


class InterestSerializer(serializers.ModelSerializer):
    class Meta:
        model = Interest
        fields = ("id", "name", "created_at")
        read_only_fields = ("id", "created_at")


class MajorSerializer(serializers.ModelSerializer):
    class Meta:
        model = Major
        fields = ("name",)


class UserInterestSerializer(serializers.ModelSerializer):
    interest = InterestSerializer(read_only=True)
    name = serializers.CharField(write_only=True)

    class Meta:
        model = UserInterest
        fields = ("id", "interest", "name", "created_at")
        read_only_fields = ("id", "interest", "created_at")

    def validate_name(self, value):
        value = normalize_name(value)
        if not value:
            raise serializers.ValidationError("وارد کردن نام علاقه‌مندی الزامی است.")
        return value

    def create(self, validated_data):
        request = self.context["request"]
        name = validated_data.pop("name")
        normalized_name = normalize_name(name)
        with transaction.atomic():
            User.objects.select_for_update().get(pk=request.user.pk)
            interest = Interest.objects.filter(name__iexact=normalized_name).first()
            if interest is None:
                raise serializers.ValidationError(
                    {
                        "name": (
                            "لطفاً یک علاقه‌مندی را از فهرست علاقه‌مندی‌های موجود "
                            "انتخاب کنید."
                        )
                    }
                )

            user_interest = UserInterest.objects.filter(
                user=request.user,
                interest=interest,
            ).first()
            created = user_interest is None
            if created:
                if (
                    UserInterest.objects.filter(user=request.user).count()
                    >= MAX_USER_INTERESTS
                ):
                    raise serializers.ValidationError(
                        {
                            "name": (
                                "حداکثر می‌توانید ۳ علاقه‌مندی به پروفایل خود اضافه کنید."
                            )
                        }
                    )
                user_interest = UserInterest.objects.create(
                    user=request.user,
                    interest=interest,
                )
        self.created = created
        return user_interest


class PortfolioItemSerializer(StrictInputMixin, serializers.ModelSerializer):
    item_type = serializers.ChoiceField(
        choices=PortfolioItem.ItemType.choices,
        required=False,
        error_messages={
            "invalid_choice": "لطفاً نوع نمونه‌کار را از گزینه‌های موجود انتخاب کنید."
        },
    )
    url = serializers.URLField(required=False, allow_blank=True)

    class Meta:
        model = PortfolioItem
        fields = (
            "id",
            "title",
            "description",
            "url",
            "item_type",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def create(self, validated_data):
        request = self.context["request"]
        profile, _ = Profile.objects.get_or_create(user=request.user)
        validated_data.pop("profile", None)
        return PortfolioItem.objects.create(profile=profile, **validated_data)


class PortfolioItemTypeSerializer(serializers.Serializer):
    value = serializers.CharField()
    english_name = serializers.CharField()
    persian_name = serializers.CharField()


class PublicProfileFieldsSerializer(serializers.ModelSerializer):
    major = serializers.SlugRelatedField(slug_field="name", read_only=True)

    class Meta:
        model = Profile
        fields = (
            "headline",
            "bio",
            "github_url",
            "linkedin_url",
            "major",
            "start_year",
            "graduation_year",
            "is_currently_studying",
            "weekly_available_hours",
        )


class PublicSkillSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="skill.name")

    class Meta:
        model = UserSkill
        fields = ("name", "proficiency_level")


class PublicInterestSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="interest.name")

    class Meta:
        model = UserInterest
        fields = ("name",)


class PublicPortfolioItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = PortfolioItem
        fields = ("title", "description", "url", "item_type", "created_at")


class OrganizationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Organization
        fields = ("id", "name", "slug")
        read_only_fields = fields


class PublicProfileDetailSerializer(serializers.ModelSerializer):
    organization = OrganizationSerializer(read_only=True)
    profile = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    interests = serializers.SerializerMethodField()
    portfolio = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "first_name",
            "last_name",
            "date_joined",
            "organization",
            "profile",
            "skills",
            "interests",
            "portfolio",
        )

    @extend_schema_field(PublicProfileFieldsSerializer(allow_null=True))
    def get_profile(self, user):
        try:
            profile = user.profile
        except Profile.DoesNotExist:
            return None
        return PublicProfileFieldsSerializer(profile).data

    @extend_schema_field(PublicSkillSerializer(many=True))
    def get_skills(self, user):
        return PublicSkillSerializer(
            user.user_skills.all(),
            many=True,
        ).data

    @extend_schema_field(PublicInterestSerializer(many=True))
    def get_interests(self, user):
        return PublicInterestSerializer(
            user.user_interests.all(),
            many=True,
        ).data

    @extend_schema_field(PublicPortfolioItemSerializer(many=True))
    def get_portfolio(self, user):
        try:
            profile = user.profile
        except Profile.DoesNotExist:
            return []
        return PublicPortfolioItemSerializer(
            profile.portfolio_items.all(),
            many=True,
        ).data


class PublicProfileSummarySerializer(serializers.ModelSerializer):
    headline = serializers.CharField(source="profile.headline")
    organization = OrganizationSerializer(read_only=True)
    major = serializers.CharField(source="profile.major.name", allow_null=True)
    start_year = serializers.IntegerField(source="profile.start_year", allow_null=True)
    graduation_year = serializers.IntegerField(
        source="profile.graduation_year",
        allow_null=True,
    )
    is_currently_studying = serializers.BooleanField(
        source="profile.is_currently_studying",
    )
    bio = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    interests = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "first_name",
            "last_name",
            "headline",
            "organization",
            "major",
            "start_year",
            "graduation_year",
            "is_currently_studying",
            "bio",
            "skills",
            "interests",
        )

    @extend_schema_field(serializers.CharField())
    def get_bio(self, user):
        return user.profile.bio[:280]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_skills(self, user):
        return [user_skill.skill.name for user_skill in user.user_skills.all()]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_interests(self, user):
        return [user_interest.interest.name for user_interest in user.user_interests.all()]


class PublicProfileSearchSerializer(serializers.Serializer):
    search = serializers.CharField(required=False, allow_blank=True)
    organization = serializers.PrimaryKeyRelatedField(
        queryset=Organization.objects.all(),
        required=False,
    )
    major = serializers.CharField(required=False, allow_blank=True)
    start_year = serializers.IntegerField(required=False, min_value=1)
    year = serializers.IntegerField(required=False, min_value=1)
    skill = serializers.CharField(required=False, allow_blank=True)
    interest = serializers.CharField(required=False, allow_blank=True)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            allowed = set(self.fields) | {"page", "page_size"}
            unknown_fields = set(data) - allowed
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: "این پارامتر پشتیبانی نمی‌شود."
                        for field in sorted(unknown_fields)
                    }
                )
        return super().to_internal_value(data)


class CurrentUserSerializer(serializers.ModelSerializer):
    organization = OrganizationSerializer(read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "organization",
        )
        read_only_fields = fields


class RegistrationReviewSerializer(serializers.ModelSerializer):
    reviewed_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "organization",
            "approval_status",
            "email_verified",
            "reviewed_by",
            "reviewed_at",
            "rejection_reason",
            "date_joined",
        )
        read_only_fields = fields


class RegistrationRejectionSerializer(StrictInputMixin, serializers.Serializer):
    rejection_reason = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=500,
        trim_whitespace=True,
    )


class ActiveTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        refresh = RefreshToken(attrs["refresh"])
        user_id = refresh.get(api_settings.USER_ID_CLAIM)
        if user_id is None:
            raise serializers.ValidationError(
                "توکن نوسازی معتبر نیست."
            )
        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist as error:
            raise serializers.ValidationError(
                "توکن نوسازی معتبر نیست."
            ) from error
        changed = user.reconcile_suspension_expiration(save=True)
        if changed:
            user.refresh_from_db()
        if refresh.get("token_version", 0) != user.token_version:
            raise AuthenticationFailed("توکن احراز هویت دیگر معتبر نیست.", code="token_revoked")
        if not user.is_active or not user.should_be_active():
            raise AuthenticationFailed(
                "حساب کاربری فعال نیست یا ثبت‌نام تأیید نشده است.",
                code="user_inactive",
            )
        data = super().validate(attrs)
        return data


class SuspendUserSerializer(StrictInputMixin, serializers.Serializer):
    suspended_until = serializers.DateTimeField()
    reason = serializers.CharField(max_length=500, trim_whitespace=True)

    def validate_suspended_until(self, value):
        from django.utils import timezone

        if value <= timezone.now():
            raise serializers.ValidationError(
                "زمان پایان تعلیق باید در آینده باشد."
            )
        return value

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError("دلیل تعلیق الزامی است.")
        return value.strip()


class ModerationReasonSerializer(StrictInputMixin, serializers.Serializer):
    reason = serializers.CharField(
        max_length=500,
        trim_whitespace=True,
        required=True,
        allow_blank=False,
    )

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError("دلیل الزامی است.")
        return value.strip()


class ModeratedUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "organization",
            "email_verified",
            "approval_status",
            "moderation_status",
            "suspended_until",
            "moderation_reason",
            "is_active",
        )
        read_only_fields = fields


class UserModerationHistorySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    actor_id = serializers.IntegerField(allow_null=True)
    target_user_id = serializers.IntegerField()
    organization_id = serializers.IntegerField(allow_null=True)
    action = serializers.ChoiceField(choices=UserModerationAction.Action.choices)
    reason = serializers.CharField()
    suspension_until = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()
