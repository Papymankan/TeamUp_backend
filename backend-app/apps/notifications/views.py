from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.generics import ListAPIView

from apps.users.pagination import PublicProfilePagination

from .models import Notification
from .serializers import NotificationSerializer


class NotificationListView(ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = NotificationSerializer
    pagination_class = PublicProfilePagination

    def get_queryset(self):
        queryset = Notification.objects.filter(recipient=self.request.user)
        status_value = self.request.query_params.get("status")
        if status_value:
            if status_value not in ("all", "read", "unread"):
                from rest_framework import serializers as drf_serializers

                raise drf_serializers.ValidationError(
                    {"status": "status must be one of: all, read, unread."}
                )
            if status_value == "read":
                queryset = queryset.filter(is_read=True)
            elif status_value == "unread":
                queryset = queryset.filter(is_read=False)
        return queryset


class NotificationUnreadCountView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        count = Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).count()
        return Response({"unread_count": count})


class NotificationMarkReadView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request, pk):
        notification = (
            Notification.objects.select_for_update()
            .filter(pk=pk, recipient=request.user)
            .first()
        )
        if notification is None:
            from django.shortcuts import get_object_or_404

            get_object_or_404(Notification, pk=pk, recipient=request.user)
        if not notification.is_read:
            notification.is_read = True
            notification.read_at = timezone.now()
            notification.save(update_fields=["is_read", "read_at"])
        return Response(NotificationSerializer(notification).data)


class NotificationMarkAllReadView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request):
        now = timezone.now()
        updated = Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).update(is_read=True, read_at=now)
        unread_count = Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).count()
        return Response({
            "updated_count": updated,
            "unread_count": unread_count,
        })
