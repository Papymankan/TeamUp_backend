from collections import Counter
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models
from django.db.models import F


def _convert_availability_and_invalidate(apps, schema_editor, old_value, new_value):
    Profile = apps.get_model("users", "Profile")
    User = apps.get_model("users", "User")
    UserRecommendationState = apps.get_model(
        "recommendations", "UserRecommendationState"
    )
    OrganizationRecommendationState = apps.get_model(
        "recommendations", "OrganizationRecommendationState"
    )
    using = schema_editor.connection.alias
    profiles = Profile.objects.using(using).filter(weekly_available_hours=old_value)
    user_ids = list(profiles.values_list("user_id", flat=True))
    if not user_ids:
        return

    organization_counts = Counter(
        User.objects.using(using)
        .filter(pk__in=user_ids, organization_id__isnull=False)
        .values_list("organization_id", flat=True)
    )
    for user_id in user_ids:
        UserRecommendationState.objects.using(using).get_or_create(user_id=user_id)
    UserRecommendationState.objects.using(using).filter(user_id__in=user_ids).update(
        recommendations_need_recalculation=True,
        source_revision=F("source_revision") + 1,
    )
    for organization_id, count in organization_counts.items():
        state, _ = OrganizationRecommendationState.objects.using(using).get_or_create(
            organization_id=organization_id
        )
        OrganizationRecommendationState.objects.using(using).filter(
            pk=state.pk
        ).update(recommendation_revision=F("recommendation_revision") + count)

    profiles.update(weekly_available_hours=new_value)


def convert_legacy_zero_to_unspecified(apps, schema_editor):
    _convert_availability_and_invalidate(
        apps, schema_editor, Decimal("0.00"), None
    )


def restore_unspecified_as_zero(apps, schema_editor):
    _convert_availability_and_invalidate(
        apps, schema_editor, None, Decimal("0.00")
    )


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0017_remove_profile_university"),
        ("recommendations", "0003_organizationrecommendationstate_processed_revision_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="profile",
            name="weekly_available_hours",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                default=None,
                max_digits=5,
                null=True,
                validators=[
                    MinValueValidator(Decimal("0.00")),
                    MaxValueValidator(Decimal("168.00")),
                ],
            ),
        ),
        # Older profile creation assigned zero without asking about availability.
        # Those ambiguous values become unspecified; rollback maps NULL to zero.
        migrations.RunPython(
            convert_legacy_zero_to_unspecified,
            restore_unspecified_as_zero,
        ),
    ]
