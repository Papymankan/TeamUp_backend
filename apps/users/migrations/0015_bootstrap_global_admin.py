import os

from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import migrations


ENABLED_VALUES = {"1", "true", "yes", "on"}
DISABLED_VALUES = {"", "0", "false", "no", "off"}


def bootstrap_initial_global_admin(apps, schema_editor):
    enabled_value = os.environ.get("BOOTSTRAP_ADMIN_ENABLED", "false").strip().lower()
    if enabled_value in DISABLED_VALUES:
        return
    if enabled_value not in ENABLED_VALUES:
        raise RuntimeError(
            "BOOTSTRAP_ADMIN_ENABLED must be a boolean value "
            "(true/false, yes/no, on/off, or 1/0)."
        )

    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not email:
        raise RuntimeError(
            "BOOTSTRAP_ADMIN_EMAIL is required when bootstrap is enabled."
        )
    if not password or not password.strip():
        raise RuntimeError(
            "BOOTSTRAP_ADMIN_PASSWORD is required when bootstrap is enabled."
        )

    try:
        validate_email(email)
    except ValidationError as error:
        raise RuntimeError(
            "BOOTSTRAP_ADMIN_EMAIL must be a valid email address."
        ) from error
    if len(email) > 254:
        raise RuntimeError(
            "BOOTSTRAP_ADMIN_EMAIL must be no more than 254 characters."
        )

    User = apps.get_model("users", "User")
    candidate = User(email=email, first_name="System", last_name="Administrator")
    try:
        validate_password(password, user=candidate)
    except ValidationError as error:
        messages = "; ".join(error.messages)
        raise RuntimeError(
            f"BOOTSTRAP_ADMIN_PASSWORD does not meet the configured "
            f"password requirements: {messages}"
        ) from error

    database = schema_editor.connection.alias
    users = User.objects.using(database)

    existing_admin = users.filter(role="global_admin").first()
    if existing_admin is not None:
        if existing_admin.email.lower() == email:
            return
        raise RuntimeError(
            "A Global Admin already exists with a different email; "
            "refusing to create another account."
        )

    if users.filter(email__iexact=email).exists():
        raise RuntimeError(
            "The bootstrap email already belongs to a non-admin account; "
            "refusing to modify it."
        )

    admin = User(
        email=email,
        first_name="System",
        last_name="Administrator",
        role="global_admin",
        organization_id=None,
        is_staff=True,
        is_superuser=True,
        is_active=True,
        password=make_password(password),
        email_verified=True,
        approval_status="approved",
        moderation_status="active",
    )
    admin.save(using=database)


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0014_organizationmanagementaction_and_more"),
    ]

    operations = [
        migrations.RunPython(
            bootstrap_initial_global_admin,
            migrations.RunPython.noop,
        ),
    ]
