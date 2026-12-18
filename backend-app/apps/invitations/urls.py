from django.urls import path

from .views import (
    InvitationAcceptView,
    InvitationDeclineView,
    InvitationSendView,
    ReceivedInvitationListView,
    SentInvitationListView,
)


urlpatterns = [
    path("", InvitationSendView.as_view(), name="invitation-send"),
    path("received/", ReceivedInvitationListView.as_view(), name="invitation-received"),
    path("sent/", SentInvitationListView.as_view(), name="invitation-sent"),
    path("<int:pk>/accept/", InvitationAcceptView.as_view(), name="invitation-accept"),
    path("<int:pk>/decline/", InvitationDeclineView.as_view(), name="invitation-decline"),
]
