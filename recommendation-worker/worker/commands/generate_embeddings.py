from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.opportunities.models import Opportunity
from worker.services.embedding_generation import (
    RecommendationStateMissing,
    generate_opportunity_embedding,
    generate_user_embedding,
)
from worker.services.embedding_provider import QwenEmbeddingProvider


class Command(BaseCommand):
    help = "Generate user and opportunity embeddings manually."

    def add_arguments(self, parser):
        parser.add_argument("--entity", choices=["users", "opportunities", "both"], default="both")
        parser.add_argument("--dirty-only", action="store_true")
        parser.add_argument("--limit", type=int)
        parser.add_argument("--database", default="default")
        parser.add_argument("--batch-size", type=int, default=100)

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be positive")
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be positive")
        try:
            provider = QwenEmbeddingProvider()
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        using = options["database"]
        totals = {"examined": 0, "generated": 0, "skipped": 0, "failed": 0}
        groups = []
        if options["entity"] in ("users", "both"):
            groups.append(("user", get_user_model(), generate_user_embedding))
        if options["entity"] in ("opportunities", "both"):
            groups.append(("opportunity", Opportunity, generate_opportunity_embedding))
        for label, model, generate in groups:
            queryset = model.objects.using(using).order_by("pk")
            if options["dirty_only"]:
                queryset = queryset.filter(Q(recommendation_state__isnull=True) | Q(recommendation_state__embedding_needs_regeneration=True))
            if limit is not None:
                remaining = limit - totals["examined"]
                if remaining <= 0:
                    break
                queryset = queryset[:remaining]
            for entity_id in queryset.values_list("pk", flat=True).iterator(chunk_size=options["batch_size"]):
                totals["examined"] += 1
                try:
                    result = generate(entity_id, provider, using=using)
                    if result == "stale":
                        totals["failed"] += 1
                        self.stderr.write(f"{label} {entity_id}: source or embedding changed during generation; retry")
                    else:
                        totals[result] += 1
                except RecommendationStateMissing as exc:
                    totals["failed"] += 1
                    self.stderr.write(f"{label} {entity_id}: {exc}")
                except Exception as exc:
                    totals["failed"] += 1
                    self.stderr.write(f"{label} {entity_id}: {type(exc).__name__}")
        self.stdout.write(" ".join(f"{key}={value}" for key, value in totals.items()))
        if totals["failed"]:
            raise CommandError("Some embeddings failed; see entity IDs above.")
