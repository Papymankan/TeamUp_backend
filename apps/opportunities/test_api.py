from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.notifications.models import Notification
from apps.users.models import Interest, Organization, PortfolioItem, Skill, User
from .models import Bookmark, Opportunity


class OpportunityAPITests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            email="opportunity-api-owner@example.com",
            password="secure-test-password",
        )
        self.other = User.objects.create_user(
            email="opportunity-api-other@example.com",
            password="secure-test-password",
        )
        self.applicant = User.objects.create_user(
            email="opportunity-api-applicant@example.com",
            password="secure-test-password",
        )
        self.skill = Skill.objects.create(name="React API Test")
        self.interest = Interest.objects.create(name="Frontend API Test")

    def opportunity_payload(self, **changes):
        payload = {
            "title": "Django Collaboration",
            "description": "<h2>Details</h2><p><strong>React</strong> work</p>",
            "category": PortfolioItem.ItemType.PROJECT,
            "weekly_time_commitment_hours": "4.50",
            "skills": [self.skill.pk],
            "interests": [self.interest.pk],
        }
        payload.update(changes)
        return payload

    def create_opportunity(self, **changes):
        defaults = {
            "owner": self.owner,
            "title": "Public project",
            "description": "<p>React development</p>",
            "category": PortfolioItem.ItemType.PROJECT,
            "weekly_time_commitment_hours": Decimal("5.00"),
        }
        defaults.update(changes)
        return Opportunity.objects.create(**defaults)

    def test_anonymous_create_is_rejected(self):
        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_authenticated_create_assigns_owner_and_draft_status(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        opportunity = Opportunity.objects.get(pk=response.data["id"])
        self.assertEqual(opportunity.owner, self.owner)
        self.assertEqual(opportunity.organization, self.owner.organization)
        self.assertEqual(opportunity.status, Opportunity.Status.DRAFT)
        self.assertEqual(list(opportunity.skills.all()), [self.skill])
        self.assertEqual(list(opportunity.interests.all()), [self.interest])

    def test_create_rejects_organization_override(self):
        self.client.force_authenticate(self.owner)
        payload = self.opportunity_payload(
            organization=Organization.objects.get(slug="organization-2").pk
        )
        response = self.client.post(
            "/api/opportunities/",
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_rejects_user_without_organization(self):
        type(self.owner).objects.filter(pk=self.owner.pk).update(
            role=User.Role.GLOBAL_ADMIN,
            organization=None
        )
        self.owner.role = User.Role.GLOBAL_ADMIN
        self.owner.organization = None
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_rejects_invalid_category_hours_and_relationship_ids(self):
        self.client.force_authenticate(self.owner)

        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(category="invalid"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(weekly_time_commitment_hours="-1"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(skills=[999999]),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_owner_patch_preserves_owner_and_omitted_fields(self):
        opportunity = self.create_opportunity(status=Opportunity.Status.DRAFT)
        self.client.force_authenticate(self.owner)

        response = self.client.patch(
            f"/api/opportunities/{opportunity.pk}/",
            {"title": "Updated title", "owner": self.other.pk, "status": "published"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.patch(
            f"/api/opportunities/{opportunity.pk}/",
            {"title": "Updated title"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        opportunity.refresh_from_db()
        self.assertEqual(opportunity.owner, self.owner)
        self.assertEqual(opportunity.status, Opportunity.Status.DRAFT)
        self.assertEqual(opportunity.description, "<p>React development</p>")

    def test_non_owner_cannot_update_or_delete(self):
        opportunity = self.create_opportunity()
        self.client.force_authenticate(self.other)

        update = self.client.patch(
            f"/api/opportunities/{opportunity.pk}/",
            {"title": "Unauthorized"},
            format="json",
        )
        delete = self.client.delete(f"/api/opportunities/{opportunity.pk}/")
        self.assertIn(update.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        self.assertIn(delete.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))

    def test_owner_delete_with_application_is_blocked_and_without_application_succeeds(self):
        opportunity = self.create_opportunity()
        Application.objects.create(
            opportunity=opportunity,
            applicant=self.applicant,
        )
        self.client.force_authenticate(self.owner)

        blocked = self.client.delete(f"/api/opportunities/{opportunity.pk}/")
        self.assertEqual(blocked.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(Opportunity.objects.filter(pk=opportunity.pk).exists())

        opportunity.applications.all().delete()
        deleted = self.client.delete(f"/api/opportunities/{opportunity.pk}/")
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)

    def test_publish_reopen_and_close_update_timestamps(self):
        draft = self.create_opportunity(status=Opportunity.Status.DRAFT)
        self.client.force_authenticate(self.owner)

        published = self.client.post(f"/api/opportunities/{draft.pk}/publish/")
        self.assertEqual(published.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, Opportunity.Status.PUBLISHED)
        self.assertIsNotNone(draft.published_at)

        closed = self.client.post(f"/api/opportunities/{draft.pk}/close/")
        self.assertEqual(closed.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, Opportunity.Status.CLOSED)
        self.assertIsNotNone(draft.closed_at)

        reopened = self.client.post(f"/api/opportunities/{draft.pk}/publish/")
        self.assertEqual(reopened.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, Opportunity.Status.PUBLISHED)
        self.assertIsNone(draft.closed_at)

        invalid = self.client.post(f"/api/opportunities/{draft.pk}/publish/")
        self.assertEqual(invalid.status_code, status.HTTP_400_BAD_REQUEST)

    def test_publish_and_close_require_owner(self):
        opportunity = self.create_opportunity(status=Opportunity.Status.DRAFT)
        self.client.force_authenticate(self.other)

        publish = self.client.post(f"/api/opportunities/{opportunity.pk}/publish/")
        close = self.client.post(f"/api/opportunities/{opportunity.pk}/close/")
        self.assertEqual(publish.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(close.status_code, status.HTTP_403_FORBIDDEN)

    def test_visibility_for_public_draft_and_closed_opportunities(self):
        published = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        draft = self.create_opportunity(title="Draft", status=Opportunity.Status.DRAFT)
        closed = self.create_opportunity(title="Closed", status=Opportunity.Status.CLOSED)
        Application.objects.create(opportunity=closed, applicant=self.applicant)

        self.client.force_authenticate(self.other)
        public_detail = self.client.get(f"/api/opportunities/{published.pk}/")
        draft_detail = self.client.get(f"/api/opportunities/{draft.pk}/")
        closed_detail = self.client.get(f"/api/opportunities/{closed.pk}/")
        self.assertEqual(public_detail.status_code, status.HTTP_200_OK)
        self.assertEqual(draft_detail.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(closed_detail.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.owner)
        owner_draft = self.client.get(f"/api/opportunities/{draft.pk}/")
        owner_closed = self.client.get(f"/api/opportunities/{closed.pk}/")
        self.assertEqual(owner_draft.status_code, status.HTTP_200_OK)
        self.assertEqual(owner_closed.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.applicant)
        applicant_closed = self.client.get(f"/api/opportunities/{closed.pk}/")
        unrelated_closed = self.client.get(
            f"/api/opportunities/{closed.pk}/"
        )
        self.assertEqual(applicant_closed.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.other)
        unrelated_closed = self.client.get(f"/api/opportunities/{closed.pk}/")
        self.assertEqual(unrelated_closed.status_code, status.HTTP_404_NOT_FOUND)

    def test_detail_application_field_is_null_for_anonymous_and_non_applicant(self):
        opportunity = self.create_opportunity(status=Opportunity.Status.PUBLISHED)

        anonymous_response = self.client.get(
            f"/api/opportunities/{opportunity.pk}/"
        )
        self.assertEqual(anonymous_response.status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.force_authenticate(self.other)
        non_applicant_response = self.client.get(
            f"/api/opportunities/{opportunity.pk}/"
        )
        self.assertEqual(non_applicant_response.status_code, status.HTTP_200_OK)
        self.assertIsNone(non_applicant_response.data["current_user_application"])

    def test_detail_application_field_contains_only_request_users_application(self):
        opportunity = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        own_application = Application.objects.create(
            opportunity=opportunity,
            applicant=self.applicant,
            message="Private applicant message",
        )
        other_application = Application.objects.create(
            opportunity=opportunity,
            applicant=self.other,
        )

        self.client.force_authenticate(self.applicant)
        own_response = self.client.get(f"/api/opportunities/{opportunity.pk}/")
        current_application = own_response.data["current_user_application"]
        self.assertEqual(current_application["id"], own_application.pk)
        self.assertEqual(current_application["status"], "Pending")
        self.assertEqual(
            parse_datetime(current_application["created_at"]),
            own_application.applied_at,
        )
        self.assertEqual(
            set(current_application),
            {"id", "status", "created_at"},
        )
        self.assertNotIn("message", current_application)
        self.assertNotEqual(current_application["id"], other_application.pk)

        self.client.force_authenticate(self.owner)
        owner_response = self.client.get(f"/api/opportunities/{opportunity.pk}/")
        self.assertIsNone(owner_response.data["current_user_application"])

    def test_detail_application_field_reflects_each_current_status(self):
        statuses = (
            (Application.Status.PENDING, "Pending"),
            (Application.Status.ACCEPTED, "Accepted"),
            (Application.Status.REJECTED, "Rejected"),
            (Application.Status.WITHDRAWN, "Withdrawn"),
        )
        self.client.force_authenticate(self.applicant)

        for application_status, expected_label in statuses:
            opportunity = self.create_opportunity(
                title=f"{application_status} opportunity",
                status=Opportunity.Status.PUBLISHED,
            )
            application = Application.objects.create(
                opportunity=opportunity,
                applicant=self.applicant,
                status=application_status,
            )
            response = self.client.get(f"/api/opportunities/{opportunity.pk}/")

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                response.data["current_user_application"]["id"],
                application.pk,
            )
            self.assertEqual(
                response.data["current_user_application"]["status"],
                expected_label,
            )

    def test_invalid_jwt_keeps_existing_authentication_behavior(self):
        opportunity = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        response = self.client.get(
            f"/api/opportunities/{opportunity.pk}/",
            HTTP_AUTHORIZATION="Bearer invalid-token",
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_public_discovery_excludes_draft_and_closed(self):
        published = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        self.create_opportunity(title="Draft", status=Opportunity.Status.DRAFT)
        self.create_opportunity(title="Closed", status=Opportunity.Status.CLOSED)

        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/opportunities/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [item["id"] for item in response.data["results"]]
        self.assertIn(published.pk, ids)
        self.assertNotIn(
            Opportunity.objects.get(title="Draft").pk,
            ids,
        )
        self.assertNotIn(
            Opportunity.objects.get(title="Closed").pk,
            ids,
        )

    def test_recent_returns_up_to_nine_latest_published_with_description_and_skills(self):
        self.client.force_authenticate(self.owner)
        now = timezone.now()
        eligible = []
        for index in range(11):
            opportunity = self.create_opportunity(
                title=f"Recent project {index}",
                status=Opportunity.Status.PUBLISHED,
                published_at=now - timedelta(minutes=index),
            )
            opportunity.skills.add(self.skill)
            eligible.append(opportunity)

        self.create_opportunity(
            title="No details",
            status=Opportunity.Status.PUBLISHED,
            published_at=now + timedelta(minutes=1),
            description=" \n ",
        )
        without_skills = self.create_opportunity(
            title="No skills",
            status=Opportunity.Status.PUBLISHED,
            published_at=now + timedelta(minutes=2),
        )
        self.create_opportunity(
            title="Draft with details",
            status=Opportunity.Status.DRAFT,
            published_at=now + timedelta(minutes=3),
        ).skills.add(self.skill)

        response = self.client.get("/api/opportunities/recent/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(response.data), {"opportunities", "metadata"})
        self.assertEqual(len(response.data["opportunities"]), 9)
        self.assertEqual(
            [item["id"] for item in response.data["opportunities"]],
            [opportunity.pk for opportunity in eligible[:9]],
        )
        self.assertNotIn(
            without_skills.pk,
            [item["id"] for item in response.data["opportunities"]],
        )
        self.assertTrue(
            all(item["description"] for item in response.data["opportunities"])
        )
        self.assertTrue(all(item["skills"] for item in response.data["opportunities"]))

    def test_recent_metadata_counts_published_opportunities_and_all_accepted_applications(self):
        self.client.force_authenticate(self.owner)
        published = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        closed = self.create_opportunity(
            title="Closed opportunity",
            status=Opportunity.Status.CLOSED,
        )
        self.create_opportunity(title="Draft opportunity", status=Opportunity.Status.DRAFT)

        Application.objects.create(
            opportunity=published,
            applicant=self.applicant,
            status=Application.Status.ACCEPTED,
        )
        Application.objects.create(
            opportunity=closed,
            applicant=self.other,
            status=Application.Status.ACCEPTED,
        )
        Application.objects.create(
            opportunity=published,
            applicant=self.other,
            status=Application.Status.PENDING,
        )

        response = self.client.get("/api/opportunities/recent/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["metadata"],
            {
                "available_opportunities": 1,
                "accepted_applications": 2,
            },
        )

    def test_mine_returns_only_owned_opportunities_and_supports_status_filter(self):
        owned = self.create_opportunity(status=Opportunity.Status.DRAFT)
        self.create_opportunity(
            owner=self.other,
            title="Other opportunity",
            status=Opportunity.Status.PUBLISHED,
        )
        self.client.force_authenticate(self.owner)

        response = self.client.get("/api/opportunities/mine/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [item["id"] for item in response.data["results"]]
        self.assertIn(owned.pk, ids)
        self.assertNotIn(
            Opportunity.objects.get(title="Other opportunity").pk,
            ids,
        )

        filtered = self.client.get("/api/opportunities/mine/?status=closed")
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(filtered.data["count"], 0)

    def test_search_category_skill_interest_and_hours_filters(self):
        self.client.force_authenticate(self.owner)
        opportunity = self.create_opportunity(
            title="Machine interface",
            description="<h2>Accessible React project</h2>",
            status=Opportunity.Status.PUBLISHED,
            weekly_time_commitment_hours=Decimal("8.00"),
        )
        opportunity.skills.add(self.skill)
        opportunity.interests.add(self.interest)

        cases = [
            "?search=machine",
            "?search=Accessible",
            "?category=project",
            f"?skills={self.skill.pk}",
            f"?interests={self.interest.pk}",
            "?min_hours=7",
            "?max_hours=8",
            f"?search=machine&category=project&skills={self.skill.pk}"
            f"&interests={self.interest.pk}&min_hours=7&max_hours=8",
        ]
        for query in cases:
            response = self.client.get(f"/api/opportunities/{query}")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertIn(opportunity.pk, [item["id"] for item in response.data["results"]])

    def test_malformed_filter_values_are_rejected(self):
        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/opportunities/?skills=abc")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.get("/api/opportunities/?category=unknown")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.get("/api/opportunities/?min_hours=-1")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_description_sanitizes_untrusted_html(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(
                description=(
                    "<h2>Safe</h2><script>alert(1)</script>"
                    "<p onclick=\"bad()\"><em>Text</em></p>"
                    '<a href="javascript:alert(1)">Unsafe</a>'
                    '<a href="https://example.com" title="Safe">Safe link</a>'
                )
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        opportunity = Opportunity.objects.get(pk=response.data["id"])
        self.assertIn("<h2>Safe</h2>", opportunity.description)
        self.assertIn("<em>Text</em>", opportunity.description)
        self.assertNotIn("<script", opportunity.description)
        self.assertNotIn("onclick", opportunity.description)
        self.assertNotIn("javascript:", opportunity.description)
        self.assertIn('href="https://example.com"', opportunity.description)

    def test_description_decodes_escaped_html_before_sanitizing(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/opportunities/",
            self.opportunity_payload(
                description=(
                    "<p>&lt;h2 onclick=\"alert(1)\"&gt;Team project&lt;/h2&gt;</p>"
                    "<p>&lt;p&gt;Build &lt;strong&gt;something useful"
                    "&lt;/strong&gt;.&lt;/p&gt;</p>"
                    "<p>&lt;a href=\"javascript:alert(1)\"&gt;Unsafe link"
                    "&lt;/a&gt;</p>"
                    "<p>&lt;img src=\"x\" onerror=\"alert(1)\"&gt;</p>"
                )
            ),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        description = response.data["description"]
        self.assertIn("<h2>Team project</h2>", description)
        self.assertIn("<strong>something useful</strong>", description)
        self.assertIn("<a>Unsafe link</a>", description)
        self.assertNotIn("&lt;h2", description)
        self.assertNotIn("onclick", description)
        self.assertNotIn("javascript:", description)
        self.assertNotIn("<img", description)
        self.assertNotIn("onerror", description)

    def test_bookmark_create_is_idempotent_and_delete_is_safe(self):
        opportunity = self.create_opportunity(
            status=Opportunity.Status.PUBLISHED,
        )
        self.client.force_authenticate(self.applicant)

        created = self.client.post(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )
        duplicate = self.client.post(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )

        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(duplicate.status_code, status.HTTP_200_OK)
        self.assertEqual(created.data["opportunity"]["is_bookmarked"], True)
        self.assertEqual(Notification.objects.count(), 0)
        self.assertEqual(
            Bookmark.objects.filter(
                user=self.applicant,
                opportunity=opportunity,
            ).count(),
            1,
        )

        deleted = self.client.delete(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )
        repeated_delete = self.client.delete(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )
        self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(repeated_delete.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            Bookmark.objects.filter(
                user=self.applicant,
                opportunity=opportunity,
            ).exists()
        )

    def test_bookmark_list_is_user_scoped_paginated_and_visibility_scoped(self):
        visible = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        closed_with_application = self.create_opportunity(
            title="Applied closed",
            status=Opportunity.Status.CLOSED,
        )
        Application.objects.create(
            opportunity=closed_with_application,
            applicant=self.applicant,
        )
        inaccessible_closed = self.create_opportunity(
            title="Unapplied closed",
            status=Opportunity.Status.CLOSED,
        )
        other_organization = Organization.objects.create(
            name="Bookmark org",
            slug="bookmark-org",
        )
        cross_organization = self.create_opportunity(
            title="Different org",
            owner=User.objects.create_user(
                email="bookmark-org-owner@example.com",
                password="secure-test-password",
                organization=other_organization,
            ),
            status=Opportunity.Status.PUBLISHED,
        )
        Bookmark.objects.create(user=self.applicant, opportunity=visible)
        Bookmark.objects.create(
            user=self.applicant,
            opportunity=closed_with_application,
        )
        Bookmark.objects.create(
            user=self.applicant,
            opportunity=inaccessible_closed,
        )
        Bookmark.objects.create(
            user=self.applicant,
            opportunity=cross_organization,
        )
        Bookmark.objects.create(user=self.other, opportunity=visible)

        self.client.force_authenticate(self.applicant)
        response = self.client.get("/api/bookmarks/?page_size=1")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertIn("bookmarked_at", response.data["results"][0])
        self.assertIn("opportunity", response.data["results"][0])
        self.assertTrue(response.data["results"][0]["opportunity"]["is_bookmarked"])
        ids = {
            entry["opportunity"]["id"]
            for entry in self.client.get("/api/bookmarks/").data["results"]
        }
        self.assertEqual(ids, {visible.pk, closed_with_application.pk})

    def test_bookmarks_are_member_only(self):
        opportunity = self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        support = User.objects.create_user(
            email="bookmark-support@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.owner.organization,
        )
        global_admin = User.objects.create_superuser(
            email="bookmark-global@example.com",
            password="secure-test-password",
        )

        for user in (support, global_admin):
            self.client.force_authenticate(user)
            self.assertEqual(
                self.client.get("/api/bookmarks/").status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/opportunities/{opportunity.pk}/bookmark/"
                ).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(
                self.client.delete(
                    f"/api/opportunities/{opportunity.pk}/bookmark/"
                ).status_code,
                status.HTTP_403_FORBIDDEN,
            )

    def test_bookmarks_follow_visibility_without_deleting_saved_rows(self):
        opportunity = self.create_opportunity(
            status=Opportunity.Status.PUBLISHED,
        )
        self.client.force_authenticate(self.owner)
        created = self.client.post(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)

        opportunity.status = Opportunity.Status.CLOSED
        opportunity.save(update_fields=["status", "updated_at"])
        closed_bookmark = self.client.post(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )
        self.assertEqual(closed_bookmark.status_code, status.HTTP_200_OK)

        opportunity.moderation_status = Opportunity.ModerationStatus.SUSPENDED
        opportunity.save(update_fields=["moderation_status", "updated_at"])
        suspended_bookmark = self.client.post(
            f"/api/opportunities/{opportunity.pk}/bookmark/"
        )
        self.assertEqual(suspended_bookmark.status_code, status.HTTP_200_OK)
        self.assertTrue(
            Bookmark.objects.filter(
                user=self.owner,
                opportunity=opportunity,
            ).exists()
        )

        other_suspended = self.create_opportunity(
            owner=self.other,
            status=Opportunity.Status.PUBLISHED,
            moderation_status=Opportunity.ModerationStatus.SUSPENDED,
        )
        inaccessible = self.client.post(
            f"/api/opportunities/{other_suspended.pk}/bookmark/"
        )
        self.assertEqual(inaccessible.status_code, status.HTTP_404_NOT_FOUND)

    def test_is_bookmarked_on_list_and_detail_and_false_for_staff(self):
        opportunity = self.create_opportunity(
            status=Opportunity.Status.PUBLISHED,
        )
        Bookmark.objects.create(user=self.applicant, opportunity=opportunity)

        self.client.force_authenticate(self.applicant)
        detail = self.client.get(f"/api/opportunities/{opportunity.pk}/")
        listing = self.client.get("/api/opportunities/")
        self.assertTrue(detail.data["is_bookmarked"])
        self.assertTrue(
            next(
                item["is_bookmarked"]
                for item in listing.data["results"]
                if item["id"] == opportunity.pk
            )
        )

        support = User.objects.create_user(
            email="bookmark-display-support@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.owner.organization,
        )
        global_admin = User.objects.create_superuser(
            email="bookmark-display-global@example.com",
            password="secure-test-password",
        )
        for staff_user in (support, global_admin):
            self.client.force_authenticate(staff_user)
            staff_detail = self.client.get(
                f"/api/opportunities/{opportunity.pk}/"
            )
            self.assertFalse(staff_detail.data["is_bookmarked"])

    def test_opportunity_and_user_deletion_cascade_bookmarks(self):
        opportunity = self.create_opportunity(
            status=Opportunity.Status.PUBLISHED,
        )
        opportunity_bookmark = Bookmark.objects.create(
            user=self.applicant,
            opportunity=opportunity,
        )
        opportunity.delete()
        self.assertFalse(Bookmark.objects.filter(pk=opportunity_bookmark.pk).exists())

        second_opportunity = self.create_opportunity(
            status=Opportunity.Status.PUBLISHED,
        )
        user_bookmark = Bookmark.objects.create(
            user=self.applicant,
            opportunity=second_opportunity,
        )
        self.applicant.delete()
        self.assertFalse(Bookmark.objects.filter(pk=user_bookmark.pk).exists())

    def test_opportunity_list_bookmark_annotation_does_not_add_per_row_queries(self):
        self.create_opportunity(status=Opportunity.Status.PUBLISHED)
        self.create_opportunity(
            title="Second public project",
            status=Opportunity.Status.PUBLISHED,
        )
        self.client.force_authenticate(self.applicant)

        with self.assertNumQueries(4):
            response = self.client.get("/api/opportunities/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            all(item["is_bookmarked"] is False for item in response.data["results"])
        )
