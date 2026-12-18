from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class NullableWeeklyAvailabilityMigrationTests(TransactionTestCase):
    migrate_from = [("users", "0017_remove_profile_university")]
    migrate_to = [("users", "0018_nullable_profile_weekly_availability")]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps

        Organization = old_apps.get_model("users", "Organization")
        User = old_apps.get_model("users", "User")
        Profile = old_apps.get_model("users", "Profile")
        organization, _ = Organization.objects.get_or_create(
            slug="weekly-availability-migration",
            defaults={
                "name": "Weekly Availability Migration",
                "is_active": True,
            },
        )
        self.organization_id = organization.pk
        users = (
            User.objects.create(
                email="legacy-zero-availability@example.com",
                password="!",
                is_active=True,
                email_verified=True,
                approval_status="approved",
                role="member",
                organization=organization,
            ),
            User.objects.create(
                email="legacy-positive-availability@example.com",
                password="!",
                is_active=True,
                email_verified=True,
                approval_status="approved",
                role="member",
                organization=organization,
            ),
        )
        self.user_ids = tuple(user.pk for user in users)
        profiles = (
            Profile.objects.create(
                user=users[0],
                weekly_available_hours=Decimal("0.00"),
            ),
            Profile.objects.create(
                user=users[1],
                weekly_available_hours=Decimal("12.50"),
            ),
        )
        self.profile_ids = tuple(profile.pk for profile in profiles)

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        executor.loader.build_graph()

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_zero_becomes_null_and_reverse_restores_null_as_zero(self):
        apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_to
        ).apps
        Profile = apps.get_model("users", "Profile")
        self.assertIsNone(
            Profile.objects.get(pk=self.profile_ids[0]).weekly_available_hours
        )
        self.assertEqual(
            Profile.objects.get(pk=self.profile_ids[1]).weekly_available_hours,
            Decimal("12.50"),
        )
        OrganizationRecommendationState = apps.get_model(
            "recommendations", "OrganizationRecommendationState"
        )
        UserRecommendationState = apps.get_model(
            "recommendations", "UserRecommendationState"
        )
        self.assertEqual(
            OrganizationRecommendationState.objects.get(
                organization_id=self.organization_id
            ).recommendation_revision,
            1,
        )
        user_state = UserRecommendationState.objects.get(
            user_id=self.user_ids[0]
        )
        self.assertEqual(user_state.source_revision, 1)
        self.assertTrue(user_state.recommendations_need_recalculation)

        MigrationExecutor(connection).migrate(self.migrate_from)
        old_apps = MigrationExecutor(connection).loader.project_state(
            self.migrate_from
        ).apps
        HistoricalProfile = old_apps.get_model("users", "Profile")
        self.assertEqual(
            HistoricalProfile.objects.get(
                pk=self.profile_ids[0]
            ).weekly_available_hours,
            Decimal("0.00"),
        )
        self.assertEqual(
            HistoricalProfile.objects.get(
                pk=self.profile_ids[1]
            ).weekly_available_hours,
            Decimal("12.50"),
        )
