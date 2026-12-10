from django.db import connection, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from apps.users.models import Organization, User
from apps.users.serializers import RegistrationSerializer


class OrganizationModelTests(TestCase):
    def setUp(self):
        self.organization_1 = Organization.objects.get(slug="organization-1")

    def test_initial_organizations_exist(self):
        self.assertTrue(
            Organization.objects.filter(slug="organization-1").exists()
        )
        self.assertTrue(
            Organization.objects.filter(slug="organization-2").exists()
        )

    def test_organization_creation_and_active_flag(self):
        organization = Organization.objects.create(
            name="Engineering Faculty",
            slug="engineering-faculty",
        )
        self.assertTrue(organization.is_active)
        organization.is_active = False
        organization.save(update_fields=["is_active", "updated_at"])
        organization.refresh_from_db()
        self.assertFalse(organization.is_active)

    def test_slug_is_unique(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Organization.objects.create(
                    name="Duplicate Organization",
                    slug="organization-1",
                )

    def test_user_can_belong_to_organization_or_be_global_account(self):
        member = User.objects.create_user(
            email="member@example.com",
            password="secure-test-password",
        )
        global_account = User.objects.create_user(
            email="global@example.com",
            password="secure-test-password",
            organization=None,
            role=User.Role.GLOBAL_ADMIN,
        )

        self.assertEqual(member.organization, self.organization_1)
        self.assertIsNone(global_account.organization)

    def test_registration_is_assigned_to_organization_1(self):
        client = APIClient()
        response = client.post(
            "/api/auth/register/",
            {
                "email": "stage4-member@example.com",
                "password": "secure-test-password",
                "first_name": "Stage",
                "last_name": "Member",
                "organization": self.organization_1.pk,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        user = User.objects.get(email="stage4-member@example.com")
        self.assertEqual(user.organization, self.organization_1)


class OrganizationMigrationTests(TransactionTestCase):
    migrate_from = [
        ("users", "0008_profile_headline"),
        ("opportunities", "0001_initial"),
        ("applications", "0002_initial"),
    ]
    migrate_to = [
        ("users", "0009_organization_and_user_relationship"),
        ("opportunities", "0002_opportunity_organization"),
        ("applications", "0003_remove_application_app_opp_applicant_unique_and_more"),
    ]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        apps = executor.loader.project_state(self.migrate_from).apps

        HistoricalUser = apps.get_model("users", "User")
        HistoricalOpportunity = apps.get_model("opportunities", "Opportunity")
        HistoricalApplication = apps.get_model("applications", "Application")

        user = HistoricalUser.objects.create(
            email="migration-user@example.com",
            password="!",
            is_active=True,
        )
        opportunity = HistoricalOpportunity.objects.create(
            owner=user,
            title="Migrated opportunity",
            category="project",
            weekly_time_commitment_hours="3.00",
            status="draft",
        )
        application = HistoricalApplication.objects.create(
            opportunity=opportunity,
            applicant=user,
            status="pending",
        )

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        executor.loader.build_graph()

        self.application_id = application.pk
        self.user_id = user.pk
        self.opportunity_id = opportunity.pk

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_migration_backfills_existing_records(self):
        apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_to
        ).apps
        Organization = apps.get_model("users", "Organization")
        User = apps.get_model("users", "User")
        Opportunity = apps.get_model("opportunities", "Opportunity")
        Application = apps.get_model("applications", "Application")

        organization_1 = Organization.objects.get(slug="organization-1")
        organization_2 = Organization.objects.get(slug="organization-2")

        self.assertTrue(organization_1.is_active)
        self.assertTrue(organization_2.is_active)
        self.assertEqual(
            Organization.objects.filter(
                slug__in=["organization-1", "organization-2"]
            ).count(),
            2,
        )

        user = User.objects.get(pk=self.user_id)
        opportunity = Opportunity.objects.get(pk=self.opportunity_id)
        application = Application.objects.get(pk=self.application_id)

        self.assertEqual(user.organization_id, organization_1.pk)
        self.assertEqual(opportunity.organization_id, organization_1.pk)
        self.assertEqual(application.opportunity_id, opportunity.pk)
        self.assertEqual(application.applicant_id, user.pk)


class RemoveProfileUniversityMigrationTests(TransactionTestCase):
    migrate_from = [("users", "0016_support_account_invitations")]
    migrate_to = [("users", "0017_remove_profile_university")]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps

        HistoricalOrganization = old_apps.get_model("users", "Organization")
        HistoricalUser = old_apps.get_model("users", "User")
        HistoricalProfile = old_apps.get_model("users", "Profile")
        organization, _ = HistoricalOrganization.objects.get_or_create(
            slug="university-removal-org",
            defaults={
                "name": "University Removal Organization",
                "is_active": True,
            },
        )
        self.organization_id = organization.pk
        self.organization_snapshot = (
            organization.name,
            organization.slug,
            organization.is_active,
        )
        user = HistoricalUser.objects.create(
            email="remove-university-migration@example.com",
            password="!",
            is_active=True,
            email_verified=True,
            approval_status="approved",
            role="member",
            organization=organization,
        )
        HistoricalProfile.objects.create(
            user=user,
            university="Obsolete text",
        )
        self.user_id = user.pk

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        executor.loader.build_graph()

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_removal_preserves_organization_and_user_relationships(self):
        apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_to
        ).apps
        Organization = apps.get_model("users", "Organization")
        User = apps.get_model("users", "User")
        Profile = apps.get_model("users", "Profile")

        organization = Organization.objects.get(pk=self.organization_id)
        user = User.objects.get(pk=self.user_id)
        profile = Profile.objects.get(user_id=self.user_id)

        self.assertEqual(
            (organization.name, organization.slug, organization.is_active),
            self.organization_snapshot,
        )
        self.assertEqual(user.organization_id, self.organization_id)
        self.assertNotIn("university", {field.name for field in Profile._meta.fields})
        self.assertIsNotNone(profile.pk)
