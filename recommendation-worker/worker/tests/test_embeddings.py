from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import ProgrammingError, connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from worker.commands.generate_embeddings import Command as EmbeddingsCommand

from apps.opportunities.models import Opportunity
from apps.recommendations.models import OpportunityEmbedding, UserEmbedding
from worker.services.embedding_generation import generate_opportunity_embedding, generate_user_embedding
from worker.services.embedding_provider import QwenEmbeddingProvider, validate_vector
from worker.services.semantic_text import opportunity_text, source_hash, user_text
from apps.users.models import Interest, Organization, PortfolioItem, Skill, User, UserInterest, UserSkill


class FakeProvider:
    model_name = "Qwen/Qwen3-Embedding-0.6B"
    model_version = "test-revision"

    def __init__(self):
        self.calls = 0
        self.callback = None
        self.texts = []

    def embed(self, text):
        self.calls += 1
        self.texts.append(text)
        if self.callback:
            self.callback()
        return [0.25] * 1024


class EmbeddingDeviceTests(SimpleTestCase):
    revision = "a" * 40

    @staticmethod
    def torch_module(cuda_available, device_name="NVIDIA RTX"):
        cuda = SimpleNamespace(
            is_available=lambda: cuda_available,
            device_count=lambda: 1 if cuda_available else 0,
            get_device_name=lambda index: device_name,
        )
        return SimpleNamespace(
            __version__="test-torch",
            version=SimpleNamespace(cuda="12.8"),
            cuda=cuda,
        )

    def test_auto_selects_cuda_when_available(self):
        torch_module = self.torch_module(True)
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "auto"}, clear=False):
            with patch("worker.services.embedding_provider.importlib.import_module", return_value=torch_module):
                provider = QwenEmbeddingProvider(revision=self.revision)
        self.assertEqual(provider.requested_device, "auto")
        self.assertEqual(provider.device, "cuda")

    def test_auto_selects_cpu_when_cuda_unavailable(self):
        torch_module = self.torch_module(False)
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "auto"}, clear=False):
            with patch("worker.services.embedding_provider.importlib.import_module", return_value=torch_module):
                provider = QwenEmbeddingProvider(revision=self.revision)
        self.assertEqual(provider.device, "cpu")

    def test_auto_falls_back_to_cpu_when_torch_is_missing(self):
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "auto"}, clear=False):
            with patch(
                "worker.services.embedding_provider.importlib.import_module",
                side_effect=ModuleNotFoundError("No module named 'torch'"),
            ):
                provider = QwenEmbeddingProvider(revision=self.revision)
        self.assertEqual(provider.device, "cpu")

    def test_explicit_cuda_fails_when_unavailable(self):
        torch_module = self.torch_module(False)
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "cuda"}, clear=False):
            with patch("worker.services.embedding_provider.importlib.import_module", return_value=torch_module):
                with self.assertRaisesRegex(ValueError, "CUDA is unavailable"):
                    QwenEmbeddingProvider(revision=self.revision)

    def test_explicit_cuda_fails_when_torch_is_missing(self):
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "cuda"}, clear=False):
            with patch(
                "worker.services.embedding_provider.importlib.import_module",
                side_effect=ModuleNotFoundError("No module named 'torch'"),
            ):
                with self.assertRaisesRegex(ValueError, "PyTorch is not installed"):
                    QwenEmbeddingProvider(revision=self.revision)

    def test_explicit_cpu_selects_cpu_without_loading_torch(self):
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "cpu"}, clear=False):
            with patch("worker.services.embedding_provider.importlib.import_module") as import_module:
                provider = QwenEmbeddingProvider(revision=self.revision)
        import_module.assert_not_called()
        self.assertEqual(provider.requested_device, "cpu")
        self.assertEqual(provider.device, "cpu")

    def test_invalid_device_configuration_is_rejected(self):
        with patch.dict("os.environ", {"TEAMUP_EMBEDDING_DEVICE": "gpu"}, clear=False):
            with self.assertRaisesRegex(ValueError, "must be one of: auto, cuda, cpu"):
                QwenEmbeddingProvider(revision=self.revision)


class EmbeddingTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Embeddings", slug="embeddings")
        self.user = User.objects.create_user(email="embedding@example.com", organization=self.organization)
        self.opportunity = Opportunity.objects.create(owner=self.user, organization=self.organization, title="پژوهش", description="<p>یادگیری <b>ماشین</b></p><script>secret()</script>", category="project", weekly_time_commitment_hours=2)
        self.provider = FakeProvider()

    def test_text_builders_order_html_and_persian(self):
        profile = self.user.profile
        profile.headline = "  پژوهشگر   هوش مصنوعی  "
        profile.bio = "<p>سلام</p>"
        profile.legacy_major = "مهندسی"
        profile.save()
        UserSkill.objects.create(user=self.user, skill=Skill.objects.create(name="Zebra"))
        UserSkill.objects.create(user=self.user, skill=Skill.objects.create(name="Alpha"), proficiency_level="expert")
        UserInterest.objects.create(user=self.user, interest=Interest.objects.create(name="پژوهش"))
        PortfolioItem.objects.create(profile=profile, title="Project", description="<b>Work</b>")
        text = user_text(self.user)
        self.assertIn("پژوهشگر هوش مصنوعی", text)
        self.assertIn("Major: مهندسی", text)
        self.assertIn("Portfolio: Project | Work", text)
        self.assertLess(text.index("Alpha"), text.index("Zebra"))
        self.assertEqual(text, user_text(self.user))
        self.assertNotIn("embedding@example.com", text)
        opportunity = opportunity_text(self.opportunity)
        self.assertIn("یادگیری ماشین", opportunity)
        self.assertNotIn("secret", opportunity)
        self.assertNotIn("<", opportunity)
        self.assertNotEqual(source_hash(text), source_hash(text + " change"))

    def test_embedding_provider_receives_canonical_plain_text(self):
        self.opportunity.description = (
            '<p class="description">Build <strong>React</strong> interfaces</p>'
            "<script>secretFunction()</script>"
            "<style>.hidden-rule { color: red; }</style>"
        )
        self.opportunity.save(update_fields=["description"])

        self.assertEqual(
            generate_opportunity_embedding(self.opportunity.pk, self.provider),
            "generated",
        )

        provider_input = self.provider.texts[0]
        self.assertIn("Description: Build React interfaces", provider_input)
        for forbidden in (
            "<",
            "description",
            "strong",
            "secretFunction",
            "hidden-rule",
            "color: red",
        ):
            self.assertNotIn(forbidden, provider_input)

    def test_empty_user_text(self):
        self.assertEqual(user_text(self.user), "")

    def test_vectors_reject_invalid_values(self):
        self.assertEqual(len(validate_vector([1] * 1024)), 1024)
        for vector in ([1] * 1023, [float("nan")] * 1024, [float("inf")] * 1024, [None] * 1024, ["1"] * 1024):
            with self.assertRaises(ValueError):
                validate_vector(vector)

    def test_success_skip_change_and_identity(self):
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "generated")
        embedding = UserEmbedding.objects.get(user=self.user)
        self.assertEqual(embedding.model_name, self.provider.model_name)
        self.assertEqual(embedding.model_version, self.provider.model_version)
        self.assertEqual(len(embedding.embedding), 1024)
        generated_at = embedding.generated_at
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "skipped")
        embedding.refresh_from_db()
        self.assertEqual(embedding.generated_at, generated_at)
        self.assertEqual(self.provider.calls, 1)
        self.user.profile.bio = "New text"
        self.user.profile.save()
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "generated")
        self.provider.model_version = "new-revision"
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "generated")
        self.assertEqual(self.provider.calls, 3)
        self.user.recommendation_state.refresh_from_db()
        self.assertFalse(self.user.recommendation_state.embedding_needs_regeneration)
        self.assertTrue(self.user.recommendation_state.recommendations_need_recalculation)

    def test_eligibility_change_does_not_regenerate(self):
        generate_user_embedding(self.user.pk, self.provider)
        self.user.profile.weekly_available_hours = 5
        self.user.profile.save()
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "skipped")
        self.assertEqual(self.provider.calls, 1)

    def test_failure_keeps_dirty(self):
        self.provider.callback = lambda: (_ for _ in ()).throw(RuntimeError("inference failed"))
        with self.assertRaises(RuntimeError):
            generate_user_embedding(self.user.pk, self.provider)
        self.user.recommendation_state.refresh_from_db()
        self.assertTrue(self.user.recommendation_state.embedding_needs_regeneration)
        self.assertFalse(UserEmbedding.objects.filter(user=self.user).exists())

    def test_revision_change_during_inference_is_stale(self):
        def change():
            profile = self.user.profile
            profile.bio = "changed"
            profile.save()

        self.provider.callback = change
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "stale")
        self.user.recommendation_state.refresh_from_db()
        self.assertTrue(self.user.recommendation_state.embedding_needs_regeneration)
        self.assertFalse(UserEmbedding.objects.filter(user=self.user).exists())

    def test_competing_newer_model_is_not_overwritten(self):
        newer = FakeProvider()
        newer.model_version = "newer-revision"
        self.provider.callback = lambda: generate_user_embedding(self.user.pk, newer)
        self.assertEqual(generate_user_embedding(self.user.pk, self.provider), "stale")
        self.assertEqual(UserEmbedding.objects.get(user=self.user).model_version, "newer-revision")

    def test_invalid_provider_vector_keeps_dirty(self):
        self.provider.embed = lambda text: [float("nan")] * 1024
        with self.assertRaises(ValueError):
            generate_user_embedding(self.user.pk, self.provider)
        self.user.recommendation_state.refresh_from_db()
        self.assertTrue(self.user.recommendation_state.embedding_needs_regeneration)
        self.assertFalse(UserEmbedding.objects.filter(user=self.user).exists())

    def test_opportunity_generation(self):
        self.assertEqual(generate_opportunity_embedding(self.opportunity.pk, self.provider), "generated")
        self.assertEqual(generate_opportunity_embedding(self.opportunity.pk, self.provider), "skipped")
        self.assertTrue(OpportunityEmbedding.objects.filter(opportunity=self.opportunity).exists())
        self.opportunity.title = "Changed"
        self.opportunity.save()
        self.assertEqual(generate_opportunity_embedding(self.opportunity.pk, self.provider), "generated")

    def test_user_embedding_does_not_select_password_hash(self):
        with CaptureQueriesContext(connection) as queries:
            generate_user_embedding(self.user.pk, self.provider)
        self.assertFalse(any('"users_user"."password"' in query["sql"] for query in queries))

    def test_command_limit_and_report(self):
        output = StringIO()
        with patch("worker.commands.generate_embeddings.QwenEmbeddingProvider", return_value=self.provider):
            call_command(EmbeddingsCommand(), entity="both", dirty_only=True, limit=1, stdout=output)
        self.assertIn("examined=1 generated=1 skipped=0 failed=0", output.getvalue())
        self.assertEqual(self.provider.calls, 1)

    def test_user_embedding_lookup_database_error_is_reported_and_stops_batch(self):
        captured_sql = []
        stderr = StringIO()
        second_user = User.objects.create_user(
            email="second-embedding@example.com",
            organization=self.organization,
        )
        sensitive_error = (
            "permission denied for table recommendations_userembedding; "
            "password=fixture-secret; value='private profile text'; "
            "postgresql://worker:fixture-secret@db.example/teamup"
        )

        def fail_user_embedding_read(execute, sql, params, many, context):
            if "recommendations_userembedding" in sql and sql.lstrip().upper().startswith("SELECT"):
                captured_sql.append(sql)
                raise ProgrammingError(sensitive_error)
            return execute(sql, params, many, context)

        with patch(
            "worker.commands.generate_embeddings.QwenEmbeddingProvider",
            return_value=self.provider,
        ), patch(
            "worker.commands.generate_embeddings.generate_opportunity_embedding"
        ) as opportunity_generator:
            with self.assertLogs(
                "worker.commands.generate_embeddings",
                level="ERROR",
            ) as logged:
                with connection.execute_wrapper(fail_user_embedding_read):
                    with self.assertRaisesRegex(
                        CommandError,
                        "permission denied for table recommendations_userembedding",
                    ):
                        call_command(
                            EmbeddingsCommand(),
                            entity="users",
                            dirty_only=True,
                            limit=2,
                            batch_size=1,
                            stderr=stderr,
                        )

        self.assertEqual(len(captured_sql), 1)
        self.assertIn("SELECT", captured_sql[0].upper())
        self.assertIn("recommendations_userembedding", captured_sql[0])
        self.assertIn("user_id", captured_sql[0])
        self.assertIn("permission denied for table recommendations_userembedding", stderr.getvalue())
        self.assertNotIn("fixture-secret", stderr.getvalue())
        self.assertNotIn("private profile text", stderr.getvalue())
        self.assertNotIn("postgresql://", stderr.getvalue())
        self.assertIn("Traceback (most recent call last)", logged.output[0])
        self.assertIn("generate_embeddings.py", logged.output[0])
        self.assertNotIn("fixture-secret", logged.output[0])
        self.assertNotIn("private profile text", logged.output[0])
        self.assertNotIn("postgresql://", logged.output[0])
        self.assertEqual(self.provider.calls, 0)
        opportunity_generator.assert_not_called()
        self.assertFalse(
            UserEmbedding.objects.filter(user__in=(self.user, second_user)).exists()
        )
        self.assertTrue(self.user.recommendation_state.embedding_needs_regeneration)

    def test_provider_requires_immutable_revision(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ValueError):
                QwenEmbeddingProvider()
        provider = QwenEmbeddingProvider(revision="a" * 40)
        self.assertIn("a" * 40, provider.model_version)
