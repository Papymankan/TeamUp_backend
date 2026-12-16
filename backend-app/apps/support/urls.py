from django.urls import path

from .views import (
    SupportTicketAssignView,
    SupportTicketCloseView,
    SupportTicketDetailView,
    SupportTicketListCreateView,
    SupportTicketMessageView,
    SupportTicketReopenView,
    SupportTicketResolveView,
    TicketTypeListView,
)


urlpatterns = [
    path("types/", TicketTypeListView.as_view(), name="support-ticket-types"),
    path("", SupportTicketListCreateView.as_view(), name="support-ticket-list"),
    path(
        "<int:ticket_id>/",
        SupportTicketDetailView.as_view(),
        name="support-ticket-detail",
    ),
    path(
        "<int:ticket_id>/messages/",
        SupportTicketMessageView.as_view(),
        name="support-ticket-messages",
    ),
    path(
        "<int:ticket_id>/assign/",
        SupportTicketAssignView.as_view(),
        name="support-ticket-assign",
    ),
    path(
        "<int:ticket_id>/resolve/",
        SupportTicketResolveView.as_view(),
        name="support-ticket-resolve",
    ),
    path(
        "<int:ticket_id>/close/",
        SupportTicketCloseView.as_view(),
        name="support-ticket-close",
    ),
    path(
        "<int:ticket_id>/reopen/",
        SupportTicketReopenView.as_view(),
        name="support-ticket-reopen",
    ),
]
