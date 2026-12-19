from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from config.views import HealthCheckView
from apps.users.urls import urlpatterns as user_urlpatterns
from apps.users.views import (
    AvailableInterestListView,
    AvailableMajorListView,
    AvailableOrganizationListView,
    AvailableSkillListView,
    PortfolioItemTypeListView,
    ModeratedUserListView,
    ModeratedUserDetailView,
    UserSuspendView,
    UserUnsuspendView,
    UserBanView,
    UserUnbanView,
    UserModerationHistoryListView,
)
from apps.opportunities.views import (
    BookmarkListView,
    ModeratedOpportunityListView,
    ModeratedOpportunityDetailView,
    OpportunitySuspendView,
    OpportunityRestoreView,
    OpportunityModerationHistoryListView,
)


urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/auth/", include(user_urlpatterns)),
    path("api/admin/", include("apps.users.management_urls")),
    path("api/account/", include("apps.users.account_urls")),
    path("api/profile/", include("apps.users.profile_urls")),
    path("api/users/", include("apps.users.public_urls")),
    path("api/recommendations/", include("apps.recommendations.urls")),
    path("api/opportunities/", include("apps.opportunities.urls")),
    path("api/bookmarks/", BookmarkListView.as_view(), name="bookmark-list"),
    path("api/applications/", include("apps.applications.urls")),
    path("api/invitations/", include("apps.invitations.urls")),
    path("api/notifications/", include("apps.notifications.urls")),
    path("api/skills/", AvailableSkillListView.as_view(), name="available-skills"),
    path("api/interests/", AvailableInterestListView.as_view(), name="available-interests"),
    path("api/majors/", AvailableMajorListView.as_view(), name="available-majors"),
    path(
        "api/portfolio-item-types/",
        PortfolioItemTypeListView.as_view(),
        name="portfolio-item-types",
    ),
    path(
        "api/organizations/",
        AvailableOrganizationListView.as_view(),
        name="available-organizations",
    ),
    path(
        "api/support/registrations/",
        include("apps.users.support_urls"),
    ),
    path(
        "api/support/tickets/",
        include("apps.support.urls"),
    ),
    path(
        "api/support/opportunities/",
        ModeratedOpportunityListView.as_view(),
        name="support-opportunity-list",
    ),
    path(
        "api/support/opportunities/<int:pk>/",
        ModeratedOpportunityDetailView.as_view(),
        name="support-opportunity-detail",
    ),
    path(
        "api/support/opportunities/<int:pk>/suspend/",
        OpportunitySuspendView.as_view(),
        name="support-opportunity-suspend",
    ),
    path(
        "api/support/opportunities/<int:pk>/restore/",
        OpportunityRestoreView.as_view(),
        name="support-opportunity-restore",
    ),
    path(
        "api/support/opportunities/moderation-history/",
        OpportunityModerationHistoryListView.as_view(),
        name="support-opportunity-moderation-history",
    ),
    path(
        "api/support/users/",
        ModeratedUserListView.as_view(),
        name="support-user-list",
    ),
    path(
        "api/support/users/<int:pk>/",
        ModeratedUserDetailView.as_view(),
        name="support-user-detail",
    ),
    path(
        "api/support/users/<int:pk>/suspend/",
        UserSuspendView.as_view(),
        name="support-user-suspend",
    ),
    path(
        "api/support/users/<int:pk>/unsuspend/",
        UserUnsuspendView.as_view(),
        name="support-user-unsuspend",
    ),
    path(
        "api/support/users/<int:pk>/ban/",
        UserBanView.as_view(),
        name="support-user-ban",
    ),
    path(
        "api/support/users/<int:pk>/unban/",
        UserUnbanView.as_view(),
        name="support-user-unban",
    ),
    path(
        "api/support/users/moderation-history/",
        UserModerationHistoryListView.as_view(),
        name="support-user-moderation-history",
    ),
    path("api/health/", HealthCheckView.as_view(), name="health"),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "api/redoc/",
        SpectacularRedocView.as_view(url_name="schema"),
        name="redoc",
    ),
]
