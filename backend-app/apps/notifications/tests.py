from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework import status

from apps.users.models import Organization, User

from .models import Notification
from .services import create_notification


class NotificationApiTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            name="Notification Org",
            slug="notification-org",
        )
        self.user = User.objects.create_user(
            email="notification-user@example.com",
            password="TestPass123!",
            organization=self.organization,
            role=User.Role.MEMBER,
        )
        self.other = User.objects.create_user(
            email="notification-other@example.com",
            password="TestPass123!",
            organization=self.organization,
            role=User.Role.MEMBER,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def make_notification(self, recipient=None, title="Test"):
        return Notification.objects.create(
            recipient=recipient or self.user,
            organization=(recipient or self.user).organization,
            title=title,
            message="Test notification message",
            event_type="test_event",
            action={
                "type": "navigate",
                "target_type": "account",
                "target_id": (recipient or self.user).pk,
            },
        )

    def test_unread_count_filter_list_and_pagination(self):
        self.make_notification(title="Unread")
        read = self.make_notification(title="Read")
        read.is_read = True
        read.read_at = read.created_at
        read.save(update_fields=["is_read", "read_at"])

        unread = self.client.get("/api/notifications/unread-count/")
        self.assertEqual(unread.status_code, status.HTTP_200_OK)
        self.assertEqual(unread.data["unread_count"], 1)

        filtered = self.client.get("/api/notifications/?status=unread&page_size=1")
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(len(filtered.data["results"]), 1)
        self.assertFalse(filtered.data["results"][0]["is_read"])

        all_notifications = self.client.get("/api/notifications/")
        self.assertEqual(all_notifications.status_code, status.HTTP_200_OK)
        self.assertIn("action", all_notifications.data["results"][0])

    def test_mark_one_is_idempotent_and_owner_scoped(self):
        notification = self.make_notification()

        first = self.client.patch(
            f"/api/notifications/{notification.pk}/read/"
        )
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        notification.refresh_from_db()
        original_read_at = notification.read_at
        self.assertTrue(notification.is_read)
        self.assertIsNotNone(original_read_at)

        second = self.client.patch(
            f"/api/notifications/{notification.pk}/read/"
        )
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        notification.refresh_from_db()
        self.assertEqual(notification.read_at, original_read_at)

        other_notification = self.make_notification(recipient=self.other)
        forbidden = self.client.patch(
            f"/api/notifications/{other_notification.pk}/read/"
        )
        self.assertEqual(forbidden.status_code, status.HTTP_404_NOT_FOUND)

    def test_mark_all_read_updates_only_recipient(self):
        own = self.make_notification()
        other = self.make_notification(recipient=self.other)

        response = self.client.patch("/api/notifications/read-all/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["updated_count"], 1)
        self.assertEqual(response.data["unread_count"], 0)

        own.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(own.is_read)
        self.assertFalse(other.is_read)

    def test_create_notification_deduplicates_by_key(self):
        first = create_notification(
            recipient=self.user,
            title="Duplicate test",
            message="Only one should exist",
            event_type="test_event",
            action={"type": "navigate", "target_type": "account", "target_id": self.user.pk},
            dedupe_key="test-dedupe:1",
        )
        second = create_notification(
            recipient=self.user,
            title="Duplicate test",
            message="Only one should exist",
            event_type="test_event",
            action={"type": "navigate", "target_type": "account", "target_id": self.user.pk},
            dedupe_key="test-dedupe:1",
        )
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(
            Notification.objects.filter(dedupe_key="test-dedupe:1").count(),
            1,
        )
