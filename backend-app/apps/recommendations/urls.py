from django.urls import path

from .views import MyRecommendedOpportunitiesView


urlpatterns = [
    path(
        "me/opportunities/",
        MyRecommendedOpportunitiesView.as_view(),
        name="my-recommended-opportunities",
    ),
]
