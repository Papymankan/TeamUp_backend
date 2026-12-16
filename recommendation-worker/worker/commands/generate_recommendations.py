from django.core.management.base import BaseCommand, CommandError

from worker.services.embedding_provider import QwenEmbeddingProvider
from worker.services.generation import GenerationError, generate_recommendations, recover_building_generation
from apps.users.models import Organization


class Command(BaseCommand):
    help = "Build and publish recommendations for one organization."

    def add_arguments(self, parser):
        parser.add_argument("organization_id", type=int)
        parser.add_argument("--force", action="store_true")
        parser.add_argument("--database", default="default")
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument("--recover-building", type=int, metavar="GENERATION_ID")

    def handle(self, *args, **options):
        organization_id = options["organization_id"]
        using = options["database"]
        try:
            if options["recover_building"] is not None:
                recover_building_generation(organization_id, options["recover_building"], using=using)
                self.stdout.write("Building generation marked failed; retry when ready.")
                return
            provider = QwenEmbeddingProvider()
            self.stdout.write(f"Building recommendations for organization {organization_id}.")
            result = generate_recommendations(organization_id, model_name=provider.model_name, model_version=provider.model_version, force=options["force"], using=using, batch_size=options["batch_size"])
        except (ValueError, GenerationError, Organization.DoesNotExist) as exc:
            raise CommandError(str(exc) or "Organization does not exist") from exc
        except Exception as exc:
            raise CommandError(f"Operation failed ({type(exc).__name__})") from exc
        self.stdout.write(f"status={result.status} generation={result.generation_id} recommendations={result.recommendation_count}")
