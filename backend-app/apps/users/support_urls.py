from django.urls import path

from .views import (
    RegistrationApproveView,
    RegistrationRejectView,
    RegistrationReviewDetailView,
    RegistrationReviewListView,
    ModeratedUserListView,
    ModeratedUserDetailView,
    UserSuspendView,
    UserUnsuspendView,
    UserBanView,
    UserUnbanView,
    UserModerationHistoryListView,
)


urlpatterns = [
    path("", RegistrationReviewListView.as_view(), name="support-registration-list"),
    path(
        "<int:pk>/",
        RegistrationReviewDetailView.as_view(),
        name="support-registration-detail",
    ),
    path(
        "<int:pk>/approve/",
        RegistrationApproveView.as_view(),
        name="support-registration-approve",
    ),
    path(
        "<int:pk>/reject/",
        RegistrationRejectView.as_view(),
        name="support-registration-reject",
    ),
    path(
        "users/",
        ModeratedUserListView.as_view(),
        name="support-user-list",
    ),
    path(
        "users/<int:pk>/",
        ModeratedUserDetailView.as_view(),
        name="support-user-detail",
    ),
    path(
        "users/<int:pk>/suspend/",
        UserSuspendView.as_view(),
        name="support-user-suspend",
    ),
    path(
        "users/<int:pk>/unsuspend/",
        UserUnsuspendView.as_view(),
        name="support-user-unsuspend",
    ),
    path(
        "users/<int:pk>/ban/",
        UserBanView.as_view(),
        name="support-user-ban",
    ),
    path(
        "users/<int:pk>/unban/",
        UserUnbanView.as_view(),
        name="support-user-unban",
    ),
    path(
        "moderation-history/",
        UserModerationHistoryListView.as_view(),
        name="support-user-moderation-history",
    ),
]
