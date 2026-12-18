from django.core.management.base import BaseCommand, CommandError

from apps.users.models import Organization
from worker.services.generation import (
    bootstrap_organization,
    bootstrap_unaffiliated_user_states,
)


class Command(BaseCommand):
    help = "Initialize recommendation state for existing organizations and entities."

    def add_arguments(self, parser):
        parser.add_argument("--confirm-source-writes-quiesced", action="store_true")
        parser.add_argument("--database", default="default")
        parser.add_argument("--batch-size", type=int, default=500)

    def handle(self, *args, **options):
        if not options["confirm_source_writes_quiesced"]:
            raise CommandError(
                "Confirm that source writes to the target database are quiesced "
                "before initializing recommendation state."
            )
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be positive")

        using = options["database"]
        organization_ids = (
            Organization.objects.using(using)
            .order_by("pk")
            .values_list("pk", flat=True)
            .iterator(chunk_size=batch_size)
        )
        initialized = 0
        for organization_id in organization_ids:
            bootstrap_organization(
                organization_id,
                using=using,
                batch_size=batch_size,
                source_writes_quiesced=True,
            )
            initialized += 1
        unaffiliated_users = bootstrap_unaffiliated_user_states(
            using=using,
            batch_size=batch_size,
            source_writes_quiesced=True,
        )
        self.stdout.write(
            f"organizations_initialized={initialized} "
            f"unaffiliated_users_initialized={unaffiliated_users}"
        )
