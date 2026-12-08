from django.urls import path
from .views import (
    ActiveTokenRefreshView,
    CurrentUserView,
    EmailVerificationResendView,
    EmailVerificationView,
    LoginView,
    LogoutView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    RegistrationView,
    SupportInvitationSetPasswordView,
)


urlpatterns = [
    path("register/", RegistrationView.as_view(), name="register"),
    path("login/", LoginView.as_view(), name="login"),
    path("me/", CurrentUserView.as_view(), name="current-user"),
    path(
        "support-invitations/set-password/",
        SupportInvitationSetPasswordView.as_view(),
        name="support-invitation-set-password",
    ),
    path("verify-email/", EmailVerificationView.as_view(), name="verify-email"),
    path(
        "resend-verification/",
        EmailVerificationResendView.as_view(),
        name="resend-verification",
    ),
    path("token/refresh/", ActiveTokenRefreshView.as_view(), name="token-refresh"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path(
        "password-reset/",
        PasswordResetRequestView.as_view(),
        name="password-reset-request",
    ),
    path(
        "password-reset/confirm/",
        PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
]
