from django.urls import path

from .views import (
    OpportunityCloseView,
    OpportunityDetailView,
    OpportunityBookmarkView,
    OpportunityListCreateView,
    OpportunityMineView,
    OpportunityPublishView,
    RecentOpportunityListView,
    ModeratedOpportunityListView,
    ModeratedOpportunityDetailView,
    OpportunitySuspendView,
    OpportunityRestoreView,
)
from apps.applications.views import ApplyToOpportunityView, OpportunityApplicantListView
from apps.recommendations.views import RecommendedUsersForOpportunityView


urlpatterns = [
    path("", OpportunityListCreateView.as_view(), name="opportunity-list"),
    path("recent/", RecentOpportunityListView.as_view(), name="opportunity-recent"),
    path("mine/", OpportunityMineView.as_view(), name="opportunity-mine"),
    path(
        "<int:pk>/apply/",
        ApplyToOpportunityView.as_view(),
        name="opportunity-apply",
    ),
    path(
        "<int:pk>/bookmark/",
        OpportunityBookmarkView.as_view(),
        name="opportunity-bookmark",
    ),
    path(
        "<int:pk>/applications/",
        OpportunityApplicantListView.as_view(),
        name="opportunity-applications",
    ),
    path(
        "<int:pk>/recommended-users/",
        RecommendedUsersForOpportunityView.as_view(),
        name="opportunity-recommended-users",
    ),
    path("<int:pk>/", OpportunityDetailView.as_view(), name="opportunity-detail"),
    path("<int:pk>/publish/", OpportunityPublishView.as_view(), name="opportunity-publish"),
    path("<int:pk>/close/", OpportunityCloseView.as_view(), name="opportunity-close"),
]
