import logging
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import generics, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenViewBase

from apps.notifications.services import create_notification

from .email_utils import password_reset_expiration_message, send_auth_email
from .organization_isolation import filter_users_for_user
from .models import (
    Interest,
    Major,
    Organization,
    PortfolioItem,
    Profile,
    Skill,
    SupportAccountInvitation,
    UserModerationAction,
    UserInterest,
    UserSkill,
)
from .pagination import PublicProfilePagination
from .serializers import (
    AccountSerializer,
    CurrentUserSerializer,
    EmailVerificationResendSerializer,
    EmailVerificationTokenSerializer,
    InterestSerializer,
    LoginSerializer,
    LogoutSerializer,
    MajorSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    SupportInvitationSetPasswordSerializer,
    PortfolioItemSerializer,
    PortfolioItemTypeSerializer,
    OrganizationSerializer,
    ProfileSerializer,
    PublicProfileDetailSerializer,
    PublicProfileSearchSerializer,
    PublicProfileSummarySerializer,
    RegistrationSerializer,
    RegistrationReviewSerializer,
    RegistrationRejectionSerializer,
    ActiveTokenRefreshSerializer,
    ModerationReasonSerializer,
    ModeratedUserSerializer,
    SuspendUserSerializer,
    SupportInvitationSetPasswordSerializer,
    UserModerationHistorySerializer,
    SkillSerializer,
    UserInterestSerializer,
    UserSkillSerializer,
)
from .permissions import (
    IsGlobalAdmin,
    IsGlobalAdminOrOrganizationSupport,
)
from .support_invitations import (
    hash_support_invitation_token,
    support_user_can_complete_invitation,
)


User = get_user_model()
logger = logging.getLogger(__name__)
EMAIL_VERIFICATION_SALT = "users.email_verification"
EMAIL_VERIFICATION_MAX_AGE = 24 * 60 * 60
EMAIL_VERIFICATION_RESEND_COOLDOWN = 5 * 60


class AuthenticationResponseSerializer(serializers.Serializer):
    user = AccountSerializer()
    access = serializers.CharField()
    refresh = serializers.CharField()


class DetailResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()


class VerificationRequiredResponseSerializer(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()
    email = serializers.EmailField()


def token_response(user):
    if not user.is_active:
        raise serializers.ValidationError(
            "برای ورود ابتدا نشانی ایمیل خود را تأیید کنید."
        )
    if not user.should_be_active():
        raise serializers.ValidationError(
            "حساب کاربری فعال نیست یا ثبت‌نام تأیید نشده است."
        )
    refresh = RefreshToken.for_user(user)
    refresh["token_version"] = user.token_version
    return {
        "user": AccountSerializer(user).data,
        "access": str(refresh.access_token),
        "refresh": str(refresh),
    }


class ActiveTokenRefreshView(TokenViewBase):
    serializer_class = ActiveTokenRefreshSerializer


class RegistrationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        request=RegistrationSerializer,
        responses={
            201: DetailResponseSerializer,
            409: VerificationRequiredResponseSerializer,
        },
    )
    def post(self, request):
        serializer = RegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        existing_user = User.objects.filter(email__iexact=email).first()
        if existing_user is not None:
            if not existing_user.is_active:
                return self.verification_required_response(email)
            raise serializers.ValidationError(
                {"email": "کاربری با این ایمیل قبلاً ثبت‌نام کرده است."}
            )

        try:
            user = serializer.save()
        except serializers.ValidationError:
            existing_user = User.objects.filter(email__iexact=email).first()
            if existing_user is not None and not existing_user.is_active:
                return self.verification_required_response(email)
            raise

        send_verification_email(user)
        logger.info("User registration completed user_id=%s", user.pk)
        return Response(
            {
                "detail": (
                    "ثبت‌نام انجام شد. برای ورود، نشانی ایمیل خود را از طریق "
                    "پیوند ارسالی تأیید کنید. اگر ایمیل را دریافت نکردید، "
                    "می‌توانید درخواست ارسال مجدد دهید."
                )
            },
            status=status.HTTP_201_CREATED,
        )

    @staticmethod
    def verification_required_response(email):
        return Response(
            {
                "code": "email_verification_required",
                "detail": (
                    "برای این ایمیل یک حساب تأییدنشده وجود دارد. "
                    "برای دریافت دوباره پیوند، درخواست ارسال مجدد کنید."
                ),
                "email": email,
            },
            status=status.HTTP_409_CONFLICT,
        )


class LoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        request=LoginSerializer,
        responses={200: AuthenticationResponseSerializer},
        description=(
            "Only active (email-verified) accounts can receive access and "
            "refresh tokens."
        ),
    )
    def post(self, request):
        serializer = LoginSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        logger.info("User login succeeded user_id=%s", user.pk)
        return Response(token_response(user))


class CurrentUserView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: CurrentUserSerializer})
    def get(self, request):
        return Response(CurrentUserSerializer(request.user).data)


def send_verification_email(user):
    if not settings.FRONTEND_URL:
        logger.warning(
            "Verification email not sent because FRONTEND_URL is unavailable "
            "or invalid."
        )
        return False

    token = signing.dumps(
        {"user_id": user.pk, "email": user.email},
        salt=EMAIL_VERIFICATION_SALT,
        compress=True,
    )
    verification_url = (
        f"{settings.FRONTEND_URL.rstrip('/')}/verify-email/"
        f"?{urlencode({'token': token})}"
    )
    return send_auth_email(
        user=user,
        subject="تأیید نشانی ایمیل در TeamUp",
        purpose="Email verification",
        template_context={
            "heading": "تأیید نشانی ایمیل",
            "introduction": (
                "ثبت‌نام شما در TeamUp با موفقیت انجام شد. برای فعال‌کردن "
                "حساب و استفاده از برنامه، نشانی ایمیل خود را با انتخاب "
                "دکمه زیر تأیید کنید."
            ),
            "button_label": "تأیید ایمیل",
            "action_url": verification_url,
            "expiration_message": (
                "این پیوند تا ۲۴ ساعت پس از ارسال معتبر است."
            ),
            "note": (
                "اگر شما در TeamUp ثبت‌نام نکرده‌اید، می‌توانید این ایمیل "
                "را نادیده بگیرید."
            ),
        },
    )


class EmailVerificationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        request=EmailVerificationTokenSerializer,
        responses={
            200: DetailResponseSerializer,
            400: OpenApiResponse(description="Verification token is invalid or expired."),
        },
    )
    def post(self, request):
        serializer = EmailVerificationTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            payload = signing.loads(
                serializer.validated_data["token"],
                salt=EMAIL_VERIFICATION_SALT,
                max_age=EMAIL_VERIFICATION_MAX_AGE,
            )
            user = User.objects.get(
                pk=payload["user_id"],
                email=payload["email"],
            )
        except (
            signing.BadSignature,
            KeyError,
            TypeError,
            ValueError,
            User.DoesNotExist,
        ) as error:
            raise serializers.ValidationError(
                {"token": "پیوند تأیید ایمیل نامعتبر یا منقضی شده است."}
            ) from error

        if user.role == User.Role.ORGANIZATION_SUPPORT:
            raise serializers.ValidationError(
                {
                    "token": (
                        "Support accounts must be activated through their "
                        "invitation link."
                    )
                }
            )
        if user.email_verified:
            return Response(
                {"detail": "نشانی ایمیل این حساب قبلاً تأیید شده است."}
            )

        user.email_verified = True
        user.save(update_fields=("email_verified",))
        logger.info("User email verified user_id=%s", user.pk)
        if user.is_active:
            detail = "نشانی ایمیل با موفقیت تأیید شد. اکنون می‌توانید وارد شوید."
        elif user.approval_status == User.ApprovalStatus.REJECTED:
            detail = "نشانی ایمیل تأیید شد، اما ثبت‌نام این حساب تأیید نشده است."
        else:
            detail = (
                "نشانی ایمیل تأیید شد. حساب شما در انتظار تأیید پشتیبان "
                "سازمان است."
            )
        return Response({"detail": detail})


class EmailVerificationResendView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "email_verification_resend"

    @extend_schema(
        request=EmailVerificationResendSerializer,
        responses={
            200: DetailResponseSerializer,
            429: OpenApiResponse(description="Resend rate limit exceeded."),
        },
    )
    def post(self, request):
        serializer = EmailVerificationResendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        response_data = {
            "detail": (
                "اگر حسابی با این نشانی نیازمند تأیید باشد، پیوند تازه‌ای "
                "برای شما ارسال خواهد شد."
            )
        }

        user = User.objects.filter(
            email__iexact=email,
            role=User.Role.MEMBER,
            email_verified=False,
        ).first()
        if user is None:
            return Response(response_data)
        if not settings.FRONTEND_URL:
            logger.warning(
                "Verification email not sent because FRONTEND_URL is unavailable "
                "or invalid."
            )
            return Response(response_data)

        cooldown_key = f"teamup_email_verification_resend:{user.pk}"
        if not cache.add(
            cooldown_key,
            "1",
            timeout=EMAIL_VERIFICATION_RESEND_COOLDOWN,
        ):
            return Response(response_data)

        if not send_verification_email(user):
            cache.delete(cooldown_key)
        return Response(response_data)


class SupportInvitationSetPasswordView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "support_invitation_set_password"

    @extend_schema(
        request=SupportInvitationSetPasswordSerializer,
        responses={
            200: DetailResponseSerializer,
            400: OpenApiResponse(
                description="The invitation or password is invalid."
            ),
            429: OpenApiResponse(description="Password setup rate limit exceeded."),
        },
    )
    def post(self, request):
        serializer = SupportInvitationSetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token_hash = hash_support_invitation_token(
            serializer.validated_data["token"]
        )

        with transaction.atomic():
            support_user_id = (
                SupportAccountInvitation.objects.filter(token_hash=token_hash)
                .values_list("support_user_id", flat=True)
                .first()
            )
            if support_user_id is None:
                raise serializers.ValidationError(
                    {"token": "Invitation is invalid, expired, or no longer valid."}
                )

            user = (
                User.objects.select_for_update(of=("self",))
                .select_related("organization")
                .filter(pk=support_user_id)
                .first()
            )
            if user is None or not support_user_can_complete_invitation(user):
                raise serializers.ValidationError(
                    {"token": "Invitation is invalid, expired, or no longer valid."}
                )

            invitation = (
                SupportAccountInvitation.objects.select_for_update()
                .filter(support_user=user, token_hash=token_hash)
                .first()
            )
            now = timezone.now()
            if (
                invitation is None
                or invitation.used_at is not None
                or invitation.expires_at <= now
            ):
                raise serializers.ValidationError(
                    {"token": "Invitation is invalid, expired, or no longer valid."}
                )

            password = serializer.validated_data["password"]
            try:
                password_validation.validate_password(password, user=user)
            except DjangoValidationError as error:
                raise serializers.ValidationError(
                    {"password": error.messages}
                ) from error

            user.set_password(password)
            user.email_verified = True
            user.approval_status = User.ApprovalStatus.APPROVED
            user.moderation_status = User.ModerationStatus.ACTIVE
            user.support_account_enabled = True
            user.save(
                update_fields=(
                    "password",
                    "email_verified",
                    "approval_status",
                    "moderation_status",
                    "support_account_enabled",
                )
            )
            invitation.used_at = now
            invitation.save(update_fields=("used_at",))

        return Response(
            {"detail": "Support account password has been set."},
            status=status.HTTP_200_OK,
        )


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=LogoutSerializer,
        responses={200: DetailResponseSerializer},
    )
    def post(self, request):
        serializer = LogoutSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.validated_data["refresh"].blacklist()
        logger.info("User logout completed user_id=%s", request.user.pk)
        return Response({"detail": "با موفقیت از حساب کاربری خارج شدید."})


class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        request=PasswordResetRequestSerializer,
        responses={200: DetailResponseSerializer},
    )
    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        response_data = {
            "detail": (
                "اگر حساب کاربری فعالی با این ایمیل وجود داشته باشد، "
                "راهنمای بازنشانی گذرواژه برای شما ارسال خواهد شد."
            )
        }

        if not settings.FRONTEND_URL:
            logger.warning(
                "Password reset email not sent because FRONTEND_URL is "
                "unavailable or invalid."
            )
            return Response(response_data)

        users = User.objects.filter(email__iexact=email, is_active=True).order_by("pk")
        for user in users:
            if not user.has_usable_password():
                continue
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_url = (
                f"{settings.FRONTEND_URL.rstrip('/')}/reset-password/confirm/"
                f"?{urlencode({'uid': uid, 'token': token})}"
            )
            send_auth_email(
                user=user,
                subject="بازنشانی گذرواژه TeamUp",
                purpose="Password reset",
                template_context={
                    "heading": "تغییر رمز عبور",
                    "introduction": (
                        "درخواست تغییر رمز عبور حساب TeamUp شما دریافت شد. "
                        "برای انتخاب رمز عبور جدید، دکمه زیر را انتخاب کنید."
                    ),
                    "button_label": "تغییر رمز عبور",
                    "action_url": reset_url,
                    "expiration_message": password_reset_expiration_message(
                        settings.PASSWORD_RESET_TIMEOUT
                    ),
                    "note": (
                        "اگر شما این درخواست را ثبت نکرده‌اید، می‌توانید این "
                        "ایمیل را نادیده بگیرید."
                    ),
                },
            )

        return Response(response_data)


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        request=PasswordResetConfirmSerializer,
        responses={200: DetailResponseSerializer},
    )
    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        logger.info(
            "Password reset completed user_id=%s",
            serializer.validated_data["user"].pk,
        )
        return Response({"detail": "گذرواژه با موفقیت بازنشانی شد."})


class AccountView(generics.RetrieveUpdateAPIView):
    serializer_class = AccountSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "patch", "head", "options"]

    def get_object(self):
        return self.request.user


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ProfileSerializer})
    def get(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        return Response(ProfileSerializer(profile).data)

    @extend_schema(request=ProfileSerializer, responses={200: ProfileSerializer})
    def patch(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        serializer = ProfileSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        logger.info("Profile updated user_id=%s", request.user.pk)
        return Response(serializer.data)


class AvailableSkillListView(generics.ListAPIView):
    serializer_class = SkillSerializer
    permission_classes = [AllowAny]
    queryset = Skill.objects.all().order_by("name")


class UserSkillListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: UserSkillSerializer(many=True)})
    def get(self, request):
        user_skills = UserSkill.objects.filter(user=request.user).select_related("skill")
        serializer = UserSkillSerializer(user_skills, many=True, context={"request": request})
        return Response(serializer.data)

    @extend_schema(
        request=UserSkillSerializer,
        responses={200: UserSkillSerializer, 201: UserSkillSerializer},
    )
    def post(self, request):
        serializer = UserSkillSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user_skill = serializer.save()
        status_code = status.HTTP_201_CREATED if getattr(serializer, "created", False) else status.HTTP_200_OK
        return Response(
            UserSkillSerializer(user_skill, context={"request": request}).data,
            status=status_code,
        )


class UserSkillDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={204: None})
    def delete(self, request, skill_id):
        user_skill = get_object_or_404(UserSkill, user=request.user, skill_id=skill_id)
        user_skill.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AvailableInterestListView(generics.ListAPIView):
    serializer_class = InterestSerializer
    permission_classes = [AllowAny]
    queryset = Interest.objects.all().order_by("name")


class AvailableMajorListView(generics.ListAPIView):
    serializer_class = MajorSerializer
    permission_classes = [AllowAny]
    queryset = Major.objects.all().order_by("name")


class UserInterestListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: UserInterestSerializer(many=True)})
    def get(self, request):
        user_interests = UserInterest.objects.filter(user=request.user).select_related("interest")
        serializer = UserInterestSerializer(user_interests, many=True, context={"request": request})
        return Response(serializer.data)

    @extend_schema(
        request=UserInterestSerializer,
        responses={200: UserInterestSerializer, 201: UserInterestSerializer},
    )
    def post(self, request):
        serializer = UserInterestSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user_interest = serializer.save()
        status_code = status.HTTP_201_CREATED if getattr(serializer, "created", False) else status.HTTP_200_OK
        return Response(
            UserInterestSerializer(user_interest, context={"request": request}).data,
            status=status_code,
        )


class UserInterestDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={204: None})
    def delete(self, request, interest_id):
        user_interest = get_object_or_404(UserInterest, user=request.user, interest_id=interest_id)
        user_interest.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PortfolioItemListCreateView(generics.ListCreateAPIView):
    serializer_class = PortfolioItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return PortfolioItem.objects.filter(profile__user=self.request.user).order_by("-created_at")


class PortfolioItemTypeListView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(responses={200: PortfolioItemTypeSerializer(many=True)})
    def get(self, request):
        persian_names = {
            PortfolioItem.ItemType.PROJECT: "پروژه",
            PortfolioItem.ItemType.ARTICLE: "مقاله",
            PortfolioItem.ItemType.TEACHING_ASSISTANT: "حل تمرین",
            PortfolioItem.ItemType.WORK_EXPERIENCE: "تجربه کاری",
            PortfolioItem.ItemType.LABORATORY_ACTIVITY: "فعالیت آزمایشگاهی",
            PortfolioItem.ItemType.OTHER: "سایر",
        }
        return Response(
            [
                {
                    "value": value,
                    "english_name": english_name,
                    "persian_name": persian_names[value],
                }
                for value, english_name in PortfolioItem.ItemType.choices
            ]
        )


PUBLIC_PROFILE_SEARCH_PARAMETERS = [
    OpenApiParameter("search", str, OpenApiParameter.QUERY, description="Case-insensitive name, organization, major, or bio search."),
    OpenApiParameter("organization", int, OpenApiParameter.QUERY, description="Organization ID; available to Global Admin only."),
    OpenApiParameter("major", str, OpenApiParameter.QUERY, description="Case-insensitive partial major match."),
    OpenApiParameter("start_year", int, OpenApiParameter.QUERY, description="Filter by calendar start year."),
    OpenApiParameter("year", int, OpenApiParameter.QUERY, description="Alias for start_year."),
    OpenApiParameter("skill", str, OpenApiParameter.QUERY, description="Case-insensitive partial skill-name match."),
    OpenApiParameter("interest", str, OpenApiParameter.QUERY, description="Case-insensitive partial interest-name match."),
    OpenApiParameter("page", int, OpenApiParameter.QUERY, description="Page number."),
    OpenApiParameter("page_size", int, OpenApiParameter.QUERY, description="Results per page, up to 50."),
]


class PublicProfileListView(generics.ListAPIView):
    serializer_class = PublicProfileSummarySerializer
    permission_classes = [IsAuthenticated]
    pagination_class = PublicProfilePagination

    @extend_schema(
        parameters=PUBLIC_PROFILE_SEARCH_PARAMETERS,
        responses={200: PublicProfileSummarySerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        filters = PublicProfileSearchSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        values = filters.validated_data

        queryset = User.objects.filter(
            role=User.Role.MEMBER,
            is_active=True,
            profile__isnull=False,
        )
        organization = values.get("organization")
        if self.request.user.role == User.Role.GLOBAL_ADMIN:
            if organization is not None:
                queryset = queryset.filter(organization_id=organization.pk)
        else:
            if organization is not None:
                raise serializers.ValidationError(
                    {
                        "organization": (
                            "فقط مدیر کل می‌تواند سازمان را برای فهرست کاربران "
                            "انتخاب کند."
                        )
                    }
                )
            queryset = filter_users_for_user(queryset, self.request.user)
        if self.request.user is not None and self.request.user.is_authenticated:
            queryset = queryset.exclude(pk=self.request.user.pk)
        queryset = queryset.select_related("profile", "organization").prefetch_related(
            "user_skills__skill",
            "user_interests__interest",
        )

        search = values.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(organization__name__icontains=search)
                | Q(profile__major__name__icontains=search)
                | Q(profile__bio__icontains=search)
            )

        major = values.get("major", "").strip()
        if major:
            queryset = queryset.filter(profile__major__name__icontains=major)

        start_year = values.get("start_year", values.get("year"))
        if start_year is not None:
            queryset = queryset.filter(profile__start_year=start_year)

        skill = values.get("skill", "").strip()
        if skill:
            queryset = queryset.filter(user_skills__skill__name__icontains=skill)

        interest = values.get("interest", "").strip()
        if interest:
            queryset = queryset.filter(user_interests__interest__name__icontains=interest)

        return queryset.distinct().order_by("id")


class PublicProfileDetailView(generics.RetrieveAPIView):
    serializer_class = PublicProfileDetailSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return filter_users_for_user(
            User.objects.filter(
                role=User.Role.MEMBER,
                is_active=True,
            )
            .select_related("profile", "organization")
            .prefetch_related(
                "user_skills__skill",
                "user_interests__interest",
                "profile__portfolio_items",
            ),
            self.request.user,
        )

    @extend_schema(responses={200: PublicProfileDetailSerializer})
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def perform_create(self, serializer):
        profile, _ = Profile.objects.get_or_create(user=self.request.user)
        serializer.save()


class PortfolioItemDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = PortfolioItemSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "patch", "delete", "head", "options"]

    def get_queryset(self):
        return PortfolioItem.objects.filter(profile__user=self.request.user).order_by("-created_at")


class AvailableOrganizationListView(generics.ListAPIView):
    serializer_class = OrganizationSerializer
    permission_classes = [AllowAny]
    authentication_classes = []
    queryset = Organization.objects.filter(is_active=True).order_by("name")


class RegistrationReviewListView(generics.ListAPIView):
    serializer_class = RegistrationReviewSerializer
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    pagination_class = PublicProfilePagination

    def get_queryset(self):
        queryset = User.objects.filter(
            role=User.Role.MEMBER,
            approval_status=User.ApprovalStatus.PENDING,
        ).select_related("organization", "reviewed_by")
        if self.request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=self.request.user.organization_id
            )
        return queryset.order_by("date_joined")


class RegistrationReviewDetailView(generics.RetrieveAPIView):
    serializer_class = RegistrationReviewSerializer
    permission_classes = [IsGlobalAdminOrOrganizationSupport]

    def get_queryset(self):
        queryset = User.objects.filter(
            role=User.Role.MEMBER,
        ).select_related("organization", "reviewed_by")
        if self.request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=self.request.user.organization_id
            )
        return queryset


class RegistrationReviewActionView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    action_status = None

    def post(self, request, pk):
        queryset = User.objects.filter(
            role=User.Role.MEMBER,
            approval_status=User.ApprovalStatus.PENDING,
        ).select_related("organization")
        if request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=request.user.organization_id
            )

        user = get_object_or_404(queryset, pk=pk)

        rejection_reason = ""
        if self.action_status == User.ApprovalStatus.REJECTED:
            serializer = RegistrationRejectionSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            rejection_reason = serializer.validated_data.get(
                "rejection_reason",
                "",
            )

        user.approval_status = self.action_status
        user.reviewed_by = request.user
        user.reviewed_at = timezone.now()
        if self.action_status == User.ApprovalStatus.REJECTED:
            user.rejection_reason = rejection_reason
        else:
            user.rejection_reason = ""

        user.save(
            update_fields=[
                "approval_status",
                "reviewed_by",
                "reviewed_at",
                "rejection_reason",
            ]
        )
        if self.action_status == User.ApprovalStatus.APPROVED:
            create_notification(
                recipient=user,
                title="ثبت‌نام شما تأیید شد",
                message="ثبت‌نام شما در TeamUp تأیید شد.",
                event_type="registration_approved",
                action={
                    "type": "navigate",
                    "target_type": "account",
                    "target_id": user.pk,
                },
                dedupe_key=f"registration-approved:{user.pk}",
            )
        else:
            create_notification(
                recipient=user,
                title="نتیجه بررسی ثبت‌نام",
                message="متأسفانه درخواست عضویت شما در TeamUp تأیید نشد.",
                event_type="registration_rejected",
                action={
                    "type": "navigate",
                    "target_type": "account",
                    "target_id": user.pk,
                },
                dedupe_key=f"registration-rejected:{user.pk}",
            )

        if self.action_status == User.ApprovalStatus.APPROVED:
            logger.info(
                "Registration approved user_id=%s reviewer_id=%s",
                user.pk,
                request.user.pk,
            )
        else:
            logger.info(
                "Registration rejected user_id=%s reviewer_id=%s",
                user.pk,
                request.user.pk,
            )
            if settings.FRONTEND_URL:
                send_auth_email(
                    user=user,
                    subject="نتیجه بررسی ثبت‌نام شما در TeamUp",
                    purpose="Registration rejection",
                    template_context={
                        "heading": "ثبت‌نام تأیید نشد",
                        "introduction": (
                            "متأسفانه درخواست عضویت شما در TeamUp تأیید نشد."
                        ),
                        "button_label": "بازگشت به TeamUp",
                        "action_url": settings.FRONTEND_URL.rstrip("/") + "/",
                        "expiration_message": "",
                        "note": "برای اطلاعات بیشتر می‌توانید با پشتیبانی سازمان تماس بگیرید.",
                    },
                )
        if self.action_status == User.ApprovalStatus.APPROVED:
            if settings.FRONTEND_URL:
                send_auth_email(
                    user=user,
                    subject="ثبت‌نام شما در TeamUp تأیید شد",
                    purpose="Registration approval",
                    template_context={
                        "heading": "ثبت‌نام تأیید شد",
                        "introduction": (
                            "ثبت‌نام شما در TeamUp تأیید شد."
                            if user.email_verified
                            else (
                                "ثبت‌نام شما تأیید شد. پس از تأیید نشانی ایمیل "
                                "می‌توانید وارد TeamUp شوید."
                            )
                        ),
                        "button_label": "ورود به TeamUp",
                        "action_url": settings.FRONTEND_URL.rstrip("/") + "/login",
                        "expiration_message": "",
                        "note": "با استفاده از ایمیل و رمز عبور خود وارد شوید.",
                    },
                )

        return Response(
            RegistrationReviewSerializer(user).data
        )


@extend_schema_view(
    post=extend_schema(
        request=None,
        responses=RegistrationReviewSerializer,
    )
)
class RegistrationApproveView(RegistrationReviewActionView):
    action_status = User.ApprovalStatus.APPROVED


@extend_schema_view(
    post=extend_schema(
        request=RegistrationRejectionSerializer,
        responses=RegistrationReviewSerializer,
    )
)
class RegistrationRejectView(RegistrationReviewActionView):
    action_status = User.ApprovalStatus.REJECTED


class ModeratedUserListView(generics.ListAPIView):
    serializer_class = ModeratedUserSerializer
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    pagination_class = PublicProfilePagination

    def get_queryset(self):
        queryset = User.objects.filter(role=User.Role.MEMBER)
        if self.request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=self.request.user.organization_id
            )
        return queryset.select_related("organization").order_by("id")


class ModeratedUserDetailView(generics.RetrieveAPIView):
    serializer_class = ModeratedUserSerializer
    permission_classes = [IsGlobalAdminOrOrganizationSupport]

    def get_queryset(self):
        queryset = User.objects.filter(role=User.Role.MEMBER)
        if self.request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=self.request.user.organization_id
            )
        return queryset.select_related("organization")


class UserModerationActionView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]
    action = None

    def post(self, request, pk):
        if self.action in (UserModerationAction.Action.BAN, UserModerationAction.Action.UNBAN) and request.user.role != User.Role.GLOBAL_ADMIN:
            raise PermissionDenied("فقط مدیر کل می‌تواند کاربران را مسدود یا رفع مسدودیت کند.")
        with transaction.atomic():
            queryset = User.objects.select_for_update().filter(
                role=User.Role.MEMBER
            )
            if request.user.role == User.Role.ORGANIZATION_SUPPORT:
                queryset = queryset.filter(
                    organization_id=request.user.organization_id
                )
            target = get_object_or_404(queryset, pk=pk)
            target.reconcile_suspension_expiration(save=False)

            if self.action == UserModerationAction.Action.SUSPEND:
                serializer = SuspendUserSerializer(data=request.data)
                serializer.is_valid(raise_exception=True)
                reason = serializer.validated_data["reason"]
                suspended_until = serializer.validated_data["suspended_until"]
                if target.moderation_status == User.ModerationStatus.BANNED:
                    raise serializers.ValidationError(
                        {"moderation_status": "کاربر دائماً مسدود شده است."}
                    )
                if target.moderation_status == User.ModerationStatus.SUSPENDED:
                    raise serializers.ValidationError(
                        {"moderation_status": "کاربر قبلاً تعلیق شده است."}
                    )
                target.moderation_status = User.ModerationStatus.SUSPENDED
                target.suspended_until = suspended_until
                target.moderation_reason = reason
                target.token_version += 1
                target.save(
                    update_fields=[
                        "moderation_status",
                        "suspended_until",
                        "moderation_reason",
                        "token_version",
                    ]
                )
                audit = UserModerationAction.objects.create(
                    actor=request.user,
                    target=target,
                    organization=target.organization,
                    action=UserModerationAction.Action.SUSPEND,
                    reason=reason,
                    suspension_until=suspended_until,
                )
                create_notification(
                    recipient=target,
                    title="حساب شما تعلیق شد",
                    message="حساب کاربری شما موقتاً تعلیق شده است.",
                    event_type="account_suspended",
                    action={
                        "type": "navigate",
                        "target_type": "account",
                        "target_id": target.pk,
                    },
                    dedupe_key=f"user-suspended:{target.pk}:{audit.pk}",
                )
            elif self.action == UserModerationAction.Action.UNSUSPEND:
                serializer = ModerationReasonSerializer(data=request.data)
                serializer.is_valid(raise_exception=True)
                reason = serializer.validated_data["reason"]
                if target.moderation_status != User.ModerationStatus.SUSPENDED:
                    raise serializers.ValidationError(
                        {"moderation_status": "کاربر در حالت تعلیق نیست."}
                    )
                target.moderation_status = User.ModerationStatus.ACTIVE
                target.suspended_until = None
                target.moderation_reason = reason
                target.save(
                    update_fields=[
                        "moderation_status",
                        "suspended_until",
                        "moderation_reason",
                    ]
                )
                audit = UserModerationAction.objects.create(
                    actor=request.user,
                    target=target,
                    organization=target.organization,
                    action=UserModerationAction.Action.UNSUSPEND,
                    reason=reason,
                )
                create_notification(
                    recipient=target,
                    title="تعلیق حساب شما پایان یافت",
                    message="حساب کاربری شما دوباره فعال شد.",
                    event_type="account_restored",
                    action={
                        "type": "navigate",
                        "target_type": "account",
                        "target_id": target.pk,
                    },
                    dedupe_key=f"user-restored:{target.pk}:{audit.pk}",
                )
            elif self.action == UserModerationAction.Action.BAN:
                if request.user.role != User.Role.GLOBAL_ADMIN:
                    raise PermissionDenied(
                        "فقط مدیر کل می‌تواند کاربران را دائماً مسدود کند."
                    )
                serializer = ModerationReasonSerializer(data=request.data)
                serializer.is_valid(raise_exception=True)
                reason = serializer.validated_data["reason"]
                if target.moderation_status == User.ModerationStatus.BANNED:
                    raise serializers.ValidationError(
                        {"moderation_status": "کاربر قبلاً مسدود شده است."}
                    )
                target.moderation_status = User.ModerationStatus.BANNED
                target.suspended_until = None
                target.moderation_reason = reason
                target.token_version += 1
                target.save(
                    update_fields=[
                        "moderation_status",
                        "suspended_until",
                        "moderation_reason",
                        "token_version",
                    ]
                )
                audit = UserModerationAction.objects.create(
                    actor=request.user,
                    target=target,
                    organization=target.organization,
                    action=UserModerationAction.Action.BAN,
                    reason=reason,
                )
                create_notification(
                    recipient=target,
                    title="حساب شما مسدود شد",
                    message="حساب کاربری شما مسدود شده است.",
                    event_type="account_banned",
                    action={
                        "type": "navigate",
                        "target_type": "account",
                        "target_id": target.pk,
                    },
                    dedupe_key=f"user-banned:{target.pk}:{audit.pk}",
                )
            elif self.action == UserModerationAction.Action.UNBAN:
                serializer = ModerationReasonSerializer(data=request.data)
                serializer.is_valid(raise_exception=True)
                reason = serializer.validated_data["reason"]
                if target.moderation_status != User.ModerationStatus.BANNED:
                    raise serializers.ValidationError({"moderation_status": "کاربر مسدود نیست."})
                target.moderation_status = User.ModerationStatus.ACTIVE
                target.suspended_until = None
                target.moderation_reason = reason
                target.save(update_fields=["moderation_status", "suspended_until", "moderation_reason"])
                audit = UserModerationAction.objects.create(
                    actor=request.user, target=target, organization=target.organization,
                    action=UserModerationAction.Action.UNBAN, reason=reason,
                )
                create_notification(
                    recipient=target,
                    title="مسدودیت حساب شما رفع شد",
                    message="مسدودیت حساب شما رفع شد. برای استفاده دوباره وارد شوید.",
                    event_type="account_unbanned",
                    action={"type": "navigate", "target_type": "account", "target_id": target.pk},
                    dedupe_key=f"user-unbanned:{target.pk}:{audit.pk}",
                )
            else:
                raise serializers.ValidationError("عملیات نامعتبر است.")

        return Response(
            ModeratedUserSerializer(target).data
        )


@extend_schema_view(
    post=extend_schema(
        request=SuspendUserSerializer,
        responses=ModeratedUserSerializer,
    )
)
class UserSuspendView(UserModerationActionView):
    action = UserModerationAction.Action.SUSPEND


@extend_schema_view(
    post=extend_schema(
        request=ModerationReasonSerializer,
        responses=ModeratedUserSerializer,
    )
)
class UserUnsuspendView(UserModerationActionView):
    action = UserModerationAction.Action.UNSUSPEND


@extend_schema_view(
    post=extend_schema(
        request=ModerationReasonSerializer,
        responses=ModeratedUserSerializer,
    )
)
class UserBanView(UserModerationActionView):
    action = UserModerationAction.Action.BAN


@extend_schema_view(post=extend_schema(request=ModerationReasonSerializer, responses=ModeratedUserSerializer))
class UserUnbanView(UserModerationActionView):
    action = UserModerationAction.Action.UNBAN


class UserModerationHistoryListView(APIView):
    permission_classes = [IsGlobalAdminOrOrganizationSupport]

    @extend_schema(
        responses=UserModerationHistorySerializer(many=True),
    )
    def get(self, request):
        queryset = UserModerationAction.objects.select_related(
            "actor",
            "target",
            "organization",
        )
        if request.user.role == User.Role.ORGANIZATION_SUPPORT:
            queryset = queryset.filter(
                organization_id=request.user.organization_id
            )
        return Response(
            [
                {
                    "id": item.pk,
                    "actor_id": item.actor_id,
                    "target_user_id": item.target_id,
                    "organization_id": item.organization_id,
                    "action": item.action,
                    "reason": item.reason,
                    "suspension_until": item.suspension_until,
                    "created_at": item.created_at,
                }
                for item in queryset.order_by("-created_at")
            ]
        )
