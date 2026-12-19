from django.contrib.auth import get_user_model
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed
from rest_framework_simplejwt.settings import api_settings


class ActiveUserJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user_id = validated_token.get(api_settings.USER_ID_CLAIM)
        if user_id is not None:
            user_model = get_user_model()
            user = user_model._default_manager.filter(
                **{api_settings.USER_ID_FIELD: user_id}
            ).first()
            if user is not None:
                user.reconcile_suspension_expiration(save=True)

        user = super().get_user(validated_token)
        if validated_token.get("token_version", 0) != user.token_version:
            raise AuthenticationFailed("توکن احراز هویت دیگر معتبر نیست.", code="token_revoked")
        if (
            not user.is_active
            or not user.should_be_active()
            or not getattr(user, "email_verified", False)
            or getattr(user, "approval_status", None) != "approved"
        ):
            raise AuthenticationFailed(
                "حساب کاربری فعال نیست یا ثبت‌نام تأیید نشده است.",
                code="user_inactive",
            )
        return user
