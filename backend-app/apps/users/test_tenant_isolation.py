from decimal import Decimal

from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.opportunities.models import Opportunity
from apps.users.models import Organization, PortfolioItem, User


class TenantIsolationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.organization_1 = Organization.objects.get(slug="organization-1")
        self.organization_2 = Organization.objects.get(slug="organization-2")

        self.member_a = User.objects.create_user(
            email="member-a@example.com",
            password="secure-test-password",
            organization=self.organization_1,
        )
        self.member_b = User.objects.create_user(
            email="member-b@example.com",
            password="secure-test-password",
            organization=self.organization_2,
        )
        self.support_1 = User.objects.create_user(
            email="support-1@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_1,
        )
        self.support_2 = User.objects.create_user(
            email="support-2@example.com",
            password="secure-test-password",
            role=User.Role.ORGANIZATION_SUPPORT,
            organization=self.organization_2,
        )
        self.global_admin = User.objects.create_superuser(
            email="tenant-global@example.com",
            password="secure-test-password",
        )

        self.opportunity_1 = Opportunity.objects.create(
            owner=self.member_a,
            organization=self.organization_1,
            title="Organization 1 opportunity",
            category=PortfolioItem.ItemType.PROJECT,
            weekly_time_commitment_hours=Decimal("4.00"),
            status=Opportunity.Status.PUBLISHED,
        )
        self.opportunity_2 = Opportunity.objects.create(
            owner=self.member_b,
            organization=self.organization_2,
            title="Organization 2 opportunity",
            category=PortfolioItem.ItemType.PROJECT,
            weekly_time_commitment_hours=Decimal("4.00"),
            status=Opportunity.Status.PUBLISHED,
        )

    def test_member_profile_discovery_is_organization_scoped(self):
        self.member_b.profile.bio = "Organization 2 profile"
        self.member_b.profile.save(update_fields=["bio"])

        self.client.force_authenticate(self.member_a)
        list_response = self.client.get("/api/users/")
        detail_response = self.client.get(f"/api/users/{self.member_b.pk}/")

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        returned_ids = {item["id"] for item in list_response.data["results"]}
        self.assertNotIn(self.member_b.pk, returned_ids)

        self.assertEqual(detail_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_support_and_global_admin_profile_access_is_distinct(self):
        self.client.force_authenticate(self.support_1)
        support_list = self.client.get("/api/users/")
        support_ids = {item["id"] for item in support_list.data["results"]}
        self.assertNotIn(self.member_b.pk, support_ids)

        self.client.force_authenticate(self.support_2)
        cross_org_detail = self.client.get(f"/api/users/{self.member_a.pk}/")
        self.assertEqual(cross_org_detail.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.global_admin)
        global_detail = self.client.get(f"/api/users/{self.member_b.pk}/")
        self.assertEqual(global_detail.status_code, status.HTTP_200_OK)

    def test_member_opportunity_discovery_and_detail_are_scoped(self):
        self.client.force_authenticate(self.member_a)

        list_response = self.client.get("/api/opportunities/")
        returned_ids = {item["id"] for item in list_response.data["results"]}
        self.assertIn(self.opportunity_1.pk, returned_ids)
        self.assertNotIn(self.opportunity_2.pk, returned_ids)

        cross_org_detail = self.client.get(
            f"/api/opportunities/{self.opportunity_2.pk}/"
        )
        self.assertEqual(cross_org_detail.status_code, status.HTTP_404_NOT_FOUND)

    def test_member_cannot_update_or_delete_other_organization_opportunity(self):
        self.client.force_authenticate(self.member_a)

        patch_response = self.client.patch(
            f"/api/opportunities/{self.opportunity_2.pk}/",
            {"title": "Unauthorized edit"},
            format="json",
        )
        delete_response = self.client.delete(
            f"/api/opportunities/{self.opportunity_2.pk}/"
        )

        self.assertEqual(patch_response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(delete_response.status_code, status.HTTP_404_NOT_FOUND)

    def test_support_and_global_admin_opportunity_scope(self):
        self.client.force_authenticate(self.support_1)
        support_detail = self.client.get(
            f"/api/opportunities/{self.opportunity_2.pk}/"
        )
        own_org_detail = self.client.get(
            f"/api/opportunities/{self.opportunity_1.pk}/"
        )
        self.assertEqual(support_detail.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(own_org_detail.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(self.global_admin)
        global_detail = self.client.get(
            f"/api/opportunities/{self.opportunity_2.pk}/"
        )
        self.assertEqual(global_detail.status_code, status.HTTP_200_OK)

    def test_cross_organization_application_creation_is_rejected(self):
        self.client.force_authenticate(self.member_a)
        response = self.client.post(
            f"/api/opportunities/{self.opportunity_2.pk}/apply/",
            {"message": "Cross-organization application"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(
            Application.objects.filter(
                opportunity=self.opportunity_2,
                applicant=self.member_a,
            ).exists()
        )

    def test_application_lists_and_status_actions_are_scoped(self):
        application_1 = Application.objects.create(
            opportunity=self.opportunity_1,
            applicant=self.member_a,
        )
        application_2 = Application.objects.create(
            opportunity=self.opportunity_2,
            applicant=self.member_b,
        )

        self.client.force_authenticate(self.member_a)
        mine = self.client.get("/api/applications/mine/")
        mine_ids = {item["id"] for item in mine.data["results"]}
        self.assertIn(application_1.pk, mine_ids)
        self.assertNotIn(application_2.pk, mine_ids)

        cross_withdraw = self.client.post(
            f"/api/applications/{application_2.pk}/withdraw/"
        )
        self.assertEqual(
            cross_withdraw.status_code,
            status.HTTP_404_NOT_FOUND,
        )

        self.client.force_authenticate(self.support_1)
        support_list = self.client.get(
            f"/api/opportunities/{self.opportunity_1.pk}/applications/"
        )
        cross_org_list = self.client.get(
            f"/api/opportunities/{self.opportunity_2.pk}/applications/"
        )
        self.assertEqual(support_list.status_code, status.HTTP_200_OK)
        self.assertEqual(cross_org_list.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(self.global_admin)
        global_list = self.client.get("/api/applications/mine/")
        self.assertEqual(global_list.status_code, status.HTTP_200_OK)
