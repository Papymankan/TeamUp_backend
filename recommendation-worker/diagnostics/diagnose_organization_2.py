"""Read-only, branch-guarded diagnostics for organization 2 recommendation generation."""

import math
import os
import sys
from pathlib import Path


WORKER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKER_ROOT))

ORGANIZATION_ID = 2
GENERATION_ID = 3


def _require_target_environment():
    if os.environ.get("TEAMUP_EXPECTED_DB_BRANCH") != "recommandation-test":
        raise RuntimeError(
            "Set TEAMUP_EXPECTED_DB_BRANCH=teamup-recommendation-test "
            "after verifying the target branch"
        )

    configured_host = os.environ.get("DB_HOST", "").strip().lower().rstrip(".")
    expected_host = os.environ.get("TEAMUP_EXPECTED_DB_HOST", "").strip().lower().rstrip(".")
    if not expected_host or configured_host != expected_host:
        raise RuntimeError("DB_HOST does not match TEAMUP_EXPECTED_DB_HOST")
    if not configured_host.endswith(".neon.tech"):
        raise RuntimeError("The configured host is not a Neon hostname")
    if os.environ.get("DB_NAME", "").strip() != "teamup":
        raise RuntimeError("The configured database name is not teamup")
    if os.environ.get("DB_SSLMODE", "").strip().lower() not in {
        "require",
        "verify-ca",
        "verify-full",
    }:
        raise RuntimeError("A TLS-verifying PostgreSQL SSL mode is required")


def _initialize_worker():
    from worker.__main__ import initialize

    initialize()

    from django.conf import settings

    database = settings.DATABASES["default"]
    expected = {
        "NAME": os.environ["DB_NAME"],
        "USER": os.environ["DB_USER"],
        "PASSWORD": os.environ["DB_PASSWORD"],
        "HOST": os.environ["DB_HOST"],
        "PORT": os.environ["DB_PORT"],
    }
    if database["ENGINE"] != "django.db.backends.postgresql":
        raise RuntimeError("Worker Django settings are not PostgreSQL")
    if any(str(database[key]) != value for key, value in expected.items()):
        raise RuntimeError("Django database settings differ from worker environment")
    if database.get("OPTIONS", {}).get("sslmode", "") != os.environ["DB_SSLMODE"].strip():
        raise RuntimeError("Django SSL mode differs from worker environment")


def _stage_pairs(stage):
    from django.db.models import BooleanField, Case, Exists, F, OuterRef, Q, Value, When

    from apps.applications.models import Application
    from apps.opportunities.models import Opportunity
    from apps.users.models import User, UserInterest, UserSkill

    filters = {"organization_id": ORGANIZATION_ID}
    if stage >= 1:
        filters["organization__is_active"] = True
    if stage >= 2:
        filters.update(
            {
                "organization__opportunities__status": Opportunity.Status.PUBLISHED,
                "organization__opportunities__moderation_status": (
                    Opportunity.ModerationStatus.NORMAL
                ),
            }
        )
    if stage >= 3:
        filters.update(
            {
                "role": User.Role.MEMBER,
                "is_active": True,
                "email_verified": True,
                "approval_status": User.ApprovalStatus.APPROVED,
                "moderation_status": User.ModerationStatus.ACTIVE,
                "profile__isnull": False,
            }
        )

    pairs = User.objects.using("default").filter(**filters)
    if stage >= 4:
        pairs = pairs.alias(
            availability_matches=Case(
                When(profile__weekly_available_hours__isnull=True, then=Value(True)),
                When(
                    profile__weekly_available_hours__gte=F(
                        "organization__opportunities__weekly_time_commitment_hours"
                    ),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        ).filter(availability_matches=True)
    if stage >= 5:
        pairs = pairs.alias(
            candidate_owner=F("organization__opportunities__owner_id")
        ).exclude(candidate_owner=F("pk"))
    if stage >= 6:
        opportunity_id = OuterRef("organization__opportunities__pk")
        blocking_applications = (
            Application.objects.using("default")
            .filter(applicant_id=OuterRef("pk"), opportunity_id=opportunity_id)
            .exclude(status=Application.Status.WITHDRAWN)
        )
        pairs = pairs.alias(
            blocking_application=Exists(blocking_applications)
        ).filter(blocking_application=False)
    if stage >= 7:
        opportunity_id = OuterRef("organization__opportunities__pk")
        shared_skills = UserSkill.objects.using("default").filter(
            user_id=OuterRef("pk"),
            skill__opportunities__pk=opportunity_id,
        )
        shared_interests = UserInterest.objects.using("default").filter(
            user_id=OuterRef("pk"),
            interest__opportunities__pk=opportunity_id,
        )
        pairs = pairs.alias(
            shared_skill=Exists(shared_skills),
            shared_interest=Exists(shared_interests),
        ).filter(Q(shared_skill=True) | Q(shared_interest=True))

    return set(
        pairs.order_by()
        .values_list("pk", "organization__opportunities__pk")
        .distinct()
    )


def _print_candidate_stages():
    from worker.services.candidate_filtering import get_eligible_candidate_pairs

    stages = (
        (0, "same-organization entity pairs"),
        (1, "active organization"),
        (2, "published, normal opportunities"),
        (3, "eligible member and existing profile"),
        (4, "availability"),
        (5, "owner exclusion"),
        (6, "application exclusion"),
        (7, "shared skill or interest"),
    )
    results = {}
    previous_count = None
    print("\nDistinct candidate-pair stages:")
    for stage, label in stages:
        pairs = _stage_pairs(stage)
        results[stage] = pairs
        count = len(pairs)
        removed = 0 if previous_count is None else previous_count - count
        print(f"  {stage}. {label}: pairs={count}, removed={removed}")
        previous_count = count

    actual_pairs = set(
        get_eligible_candidate_pairs(ORGANIZATION_ID, using="default")
    )
    if actual_pairs != results[7]:
        raise AssertionError(
            "Staged pair counts disagree with get_eligible_candidate_pairs"
        )
    print(f"  Actual worker function final pairs: {len(actual_pairs)} (stage match verified)")
    return results


def _print_member_associations(stage_pairs):
    from apps.opportunities.models import Opportunity
    from apps.users.models import User, UserInterest, UserSkill

    members = User.objects.using("default").filter(
        organization_id=ORGANIZATION_ID,
        role=User.Role.MEMBER,
    ).order_by("pk")
    print("\nOrganization member associations and opportunity overlap:")
    for member in members:
        skills = list(
            UserSkill.objects.using("default")
            .filter(user_id=member.pk)
            .order_by("skill__name", "skill_id")
            .values_list("skill_id", "skill__name")
        )
        interests = list(
            UserInterest.objects.using("default")
            .filter(user_id=member.pk)
            .order_by("interest__name", "interest_id")
            .values_list("interest_id", "interest__name")
        )
        skill_ids = [skill_id for skill_id, _ in skills]
        interest_ids = [interest_id for interest_id, _ in interests]
        skill_opportunities = set(
            Opportunity.objects.using("default")
            .filter(
                organization_id=ORGANIZATION_ID,
                status=Opportunity.Status.PUBLISHED,
                skills__pk__in=skill_ids,
            )
            .values_list("pk", flat=True)
            .distinct()
        )
        interest_opportunities = set(
            Opportunity.objects.using("default")
            .filter(
                organization_id=ORGANIZATION_ID,
                status=Opportunity.Status.PUBLISHED,
                interests__pk__in=interest_ids,
            )
            .values_list("pk", flat=True)
            .distinct()
        )
        shared_opportunities = skill_opportunities | interest_opportunities
        eligible = {
            opportunity_id
            for user_id, opportunity_id in stage_pairs[3]
            if user_id == member.pk
        }
        available = {
            opportunity_id
            for user_id, opportunity_id in stage_pairs[4]
            if user_id == member.pk
        }
        after_owner = {
            opportunity_id
            for user_id, opportunity_id in stage_pairs[5]
            if user_id == member.pk
        }
        after_applications = {
            opportunity_id
            for user_id, opportunity_id in stage_pairs[6]
            if user_id == member.pk
        }
        final_pairs = {
            opportunity_id
            for user_id, opportunity_id in stage_pairs[7]
            if user_id == member.pk
        }
        matched_survivors = shared_opportunities & final_pairs

        print(
            f"  user_id={member.pk}; "
            f"skills={[name for _, name in skills]}; "
            f"interests={[name for _, name in interests]}"
        )
        print(
            f"    published_skill_opportunity_ids={sorted(skill_opportunities)}; "
            f"published_interest_opportunity_ids={sorted(interest_opportunities)}"
        )
        print(
            "    matching_pair_ids="
            f"{sorted(shared_opportunities)}; "
            f"eligible_ids={sorted(shared_opportunities & eligible)}; "
            f"available_ids={sorted(shared_opportunities & available)}; "
            f"after_owner_ids={sorted(shared_opportunities & after_owner)}; "
            f"after_application_ids={sorted(shared_opportunities & after_applications)}; "
            f"final_ids={sorted(matched_survivors)}"
        )


def _print_embedding_states(generation):
    from apps.opportunities.models import Opportunity
    from apps.recommendations.models import (
        OpportunityEmbedding,
        OpportunityRecommendationState,
        UserEmbedding,
        UserRecommendationState,
    )
    from apps.users.models import User
    from worker.services.semantic_text import opportunity_text, source_hash, user_text

    users = list(
        User.objects.using("default")
        .filter(organization_id=ORGANIZATION_ID, role=User.Role.MEMBER)
        .select_related("profile__major")
        .prefetch_related(
            "profile__portfolio_items",
            "user_skills__skill",
            "user_interests__interest",
        )
        .order_by("pk")
    )
    opportunities = list(
        Opportunity.objects.using("default")
        .filter(organization_id=ORGANIZATION_ID)
        .prefetch_related("skills", "interests")
        .order_by("pk")
    )
    user_ids = [user.pk for user in users]
    opportunity_ids = [opportunity.pk for opportunity in opportunities]
    user_states = UserRecommendationState.objects.using("default").in_bulk(
        user_ids, field_name="user_id"
    )
    opportunity_states = OpportunityRecommendationState.objects.using(
        "default"
    ).in_bulk(opportunity_ids, field_name="opportunity_id")
    user_embeddings = UserEmbedding.objects.using("default").in_bulk(
        user_ids, field_name="user_id"
    )
    opportunity_embeddings = OpportunityEmbedding.objects.using("default").in_bulk(
        opportunity_ids, field_name="opportunity_id"
    )

    print("\nEmbedding summary:")
    print(
        f"  member_users={len(users)}; user_embeddings={len(user_embeddings)}; "
        f"organization_opportunities={len(opportunities)}; "
        f"opportunity_embeddings={len(opportunity_embeddings)}"
    )
    for label, embeddings in (
        ("user", user_embeddings.values()),
        ("opportunity", opportunity_embeddings.values()),
    ):
        model_identities = sorted(
            {(embedding.model_name, embedding.model_version) for embedding in embeddings}
        )
        print(f"  {label}_model_identities={model_identities}")

    def report(kind, entity_id, state, embedding, canonical_text):
        digest = source_hash(canonical_text)
        stored_hash = embedding.source_hash if embedding is not None else None
        hash_matches = stored_hash == digest if embedding is not None else False
        model_matches = (
            (embedding.model_name, embedding.model_version)
            == (generation.model_name, generation.model_version)
            if embedding is not None and generation is not None
            else False
        )
        print(
            f"  {kind}_id={entity_id}; "
            f"state_exists={state is not None}; "
            f"source_revision={getattr(state, 'source_revision', None)}; "
            f"embedding_needs_regeneration="
            f"{getattr(state, 'embedding_needs_regeneration', None)}; "
            f"recommendations_need_recalculation="
            f"{getattr(state, 'recommendations_need_recalculation', None)}; "
            f"embedding_exists={embedding is not None}; "
            f"model_name={getattr(embedding, 'model_name', None)}; "
            f"model_version={getattr(embedding, 'model_version', None)}; "
            f"generation_model_match={model_matches}; "
            f"canonical_hash_match={hash_matches}; "
            f"stored_hash_prefix={stored_hash[:12] if stored_hash else None}; "
            f"current_hash_prefix={digest[:12]}"
        )

    print("  Per-member embedding state:")
    for user in users:
        report(
            "user",
            user.pk,
            user_states.get(user.pk),
            user_embeddings.get(user.pk),
            user_text(user),
        )
    print("  Per-opportunity embedding state:")
    for opportunity in opportunities:
        report(
            "opportunity",
            opportunity.pk,
            opportunity_states.get(opportunity.pk),
            opportunity_embeddings.get(opportunity.pk),
            opportunity_text(opportunity),
        )
    print(
        "  Note: embedding rows do not store source_revision. The worker validates "
        "embedding currency using the state dirty flag, generation model identity, "
        "and the canonical-text source_hash."
    )


def _print_generation_and_scoring():
    from apps.recommendations.models import Recommendation, RecommendationGeneration
    from worker.services.recommendation_calculation import (
        calculate_organization_recommendations,
    )

    generation = RecommendationGeneration.objects.using("default").filter(
        pk=GENERATION_ID,
        organization_id=ORGANIZATION_ID,
    ).first()
    if generation is None:
        print(f"\nGeneration {GENERATION_ID} does not exist for organization {ORGANIZATION_ID}.")
        return None

    persisted_count = Recommendation.objects.using("default").filter(
        generation_id=generation.pk
    ).count()
    print("\nGeneration record:")
    print(
        f"  id={generation.pk}; status={generation.status}; "
        f"model_name={generation.model_name}; "
        f"model_version={generation.model_version}; "
        f"persisted_recommendations={persisted_count}"
    )

    result = calculate_organization_recommendations(
        ORGANIZATION_ID,
        model_name=generation.model_name,
        model_version=generation.model_version,
        using="default",
    )
    selected_scores = [row.similarity_score for row in result.recommendations]
    print("\nRead-only worker calculation:")
    print(
        f"  examined_pairs={result.examined_pairs}; "
        f"scored_pairs={result.scored_pairs}; "
        f"skipped_pairs_by_reason={result.skipped_pairs_by_reason}; "
        f"selected_rows={len(result.recommendations)}; "
        f"rows_with_user_rank={sum(row.user_rank is not None for row in result.recommendations)}; "
        f"rows_with_opportunity_rank="
        f"{sum(row.opportunity_rank is not None for row in result.recommendations)}; "
        f"selected_scores_finite={all(math.isfinite(score) for score in selected_scores)}; "
        f"selected_score_min={min(selected_scores) if selected_scores else None}; "
        f"selected_score_max={max(selected_scores) if selected_scores else None}"
    )
    return generation


def main():
    _require_target_environment()
    _initialize_worker()

    from django.db import connection, transaction

    with transaction.atomic(using="default"):
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                """
                SELECT current_database(), current_user,
                       inet_server_addr()::text, inet_server_port()
                """
            )
            database_name, database_role, server_address, server_port = cursor.fetchone()

        if database_name != "teamup":
            raise RuntimeError("Connected database is not teamup")
        if database_role != os.environ["DB_USER"]:
            raise RuntimeError("Connected database role differs from configured worker role")
        if server_address is None:
            raise RuntimeError("Database server address could not be verified")

        print(
            "Verified read-only target: "
            f"database={database_name}; role={database_role}; "
            f"server_address={server_address}; port={server_port}; "
            "expected_branch=prod-bk; configured_host_matches_expected=True"
        )

        stage_pairs = _print_candidate_stages()
        _print_member_associations(stage_pairs)
        generation = _print_generation_and_scoring()
        _print_embedding_states(generation)


if __name__ == "__main__":
    main()
