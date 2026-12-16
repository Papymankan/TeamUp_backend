import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


CATEGORY_NAMES = {
    "general": "General",
    "account": "Account",
    "technical": "Technical",
    "opportunity": "Opportunity",
    "other": "Other",
}


def migrate_categories_to_ticket_types(apps, schema_editor):
    Organization = apps.get_model("users", "Organization")
    SupportTicket = apps.get_model("support", "SupportTicket")
    TicketType = apps.get_model("support", "TicketType")
    database = schema_editor.connection.alias

    TicketType.objects.using(database).bulk_create(
        [
            TicketType(
                organization_id=organization_id,
                name=name,
                slug=slug,
                is_active=True,
            )
            for organization_id in Organization.objects.using(database).values_list(
                "pk",
                flat=True,
            )
            for slug, name in CATEGORY_NAMES.items()
        ]
    )
    ticket_types = {
        (ticket_type.organization_id, ticket_type.slug): ticket_type.pk
        for ticket_type in TicketType.objects.using(database).all()
    }
    for (organization_id, slug), ticket_type_id in ticket_types.items():
        SupportTicket.objects.using(database).filter(
            organization_id=organization_id,
            category=slug,
        ).update(ticket_type_id=ticket_type_id)


def restore_categories(apps, schema_editor):
    SupportTicket = apps.get_model("support", "SupportTicket")
    database = schema_editor.connection.alias
    unknown_slugs = list(
        SupportTicket.objects.using(database)
        .exclude(ticket_type__slug__in=CATEGORY_NAMES)
        .values_list("ticket_type__slug", flat=True)
        .distinct()
    )
    if unknown_slugs:
        raise RuntimeError(
            "Cannot reverse ticket-type migration; ticket types have slugs "
            f"that are not representable as legacy categories: {unknown_slugs!r}"
        )
    for slug in CATEGORY_NAMES:
        SupportTicket.objects.using(database).filter(
            ticket_type__slug=slug
        ).update(category=slug)


class Migration(migrations.Migration):

    dependencies = [
        ("support", "0001_initial"),
        ("users", "0013_alter_usermoderationaction_target"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="TicketType",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=120)),
                ("slug", models.SlugField(max_length=120)),
                ("description", models.TextField(blank=True)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="support_ticket_types",
                        to="users.organization",
                    ),
                ),
            ],
            options={"ordering": ["name", "pk"]},
        ),
        migrations.CreateModel(
            name="SupportSpecialization",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "support_user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="support_specializations",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "ticket_type",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="support_specializations",
                        to="support.tickettype",
                    ),
                ),
            ],
            options={"ordering": ["support_user_id", "ticket_type_id"]},
        ),
        migrations.AddField(
            model_name="supportticket",
            name="ticket_type",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tickets",
                to="support.tickettype",
            ),
        ),
        migrations.RunPython(
            migrate_categories_to_ticket_types,
            restore_categories,
        ),
        migrations.RemoveConstraint(
            model_name="supportticket",
            name="spt_ticket_category_valid",
        ),
        migrations.RemoveField(
            model_name="supportticket",
            name="category",
        ),
        migrations.AlterField(
            model_name="supportticket",
            name="ticket_type",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tickets",
                to="support.tickettype",
            ),
        ),
        migrations.AddIndex(
            model_name="tickettype",
            index=models.Index(
                fields=["organization", "is_active", "name"],
                name="spt_type_org_active_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="tickettype",
            constraint=models.UniqueConstraint(
                fields=("organization", "slug"),
                name="spt_type_org_slug_unique",
            ),
        ),
        migrations.AddConstraint(
            model_name="tickettype",
            constraint=models.CheckConstraint(
                condition=models.Q(("name", ""), _negated=True),
                name="spt_type_name_nonempty",
            ),
        ),
        migrations.AddConstraint(
            model_name="tickettype",
            constraint=models.CheckConstraint(
                condition=models.Q(("slug", ""), _negated=True),
                name="spt_type_slug_nonempty",
            ),
        ),
        migrations.AddIndex(
            model_name="supportspecialization",
            index=models.Index(
                fields=["ticket_type", "support_user"],
                name="spt_type_support_user_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportspecialization",
            constraint=models.UniqueConstraint(
                fields=("support_user", "ticket_type"),
                name="spt_user_type_unique",
            ),
        ),
    ]
