import os
import subprocess
import sys
from pathlib import Path
from unittest import skipUnless

from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase


WORKER_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = WORKER_ROOT.parent / "backend-app"


class WorkerArchitectureTests(SimpleTestCase):
    def run_worker(self, *args, overrides=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("DB_", "DJANGO_", "TEAMUP_", "WORKER_"))}
        env.update(overrides or {})
        return subprocess.run([sys.executable, "-m", "worker", *args], cwd=WORKER_ROOT, env=env, capture_output=True, text=True, timeout=30)

    def config(self):
        return {"DJANGO_SECRET_KEY": "local-test-only", "DB_ENGINE": "postgresql", "DB_NAME": "local_test", "DB_USER": "local_user", "DB_PASSWORD": "secret-never-print", "DB_HOST": "127.0.0.1", "DB_PORT": "65439", "DB_SSLMODE": "disable", "TEAMUP_EMBEDDING_MODEL_REVISION": "a" * 40}

    def test_help_needs_no_django_or_database(self):
        result = self.run_worker("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("recommendations", result.stdout)

    def test_missing_and_invalid_configuration_fail_closed(self):
        missing = self.run_worker("check")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("Missing explicit", missing.stderr)
        config = self.config()
        config["DB_ENGINE"] = "sqlite"
        invalid = self.run_worker("recommendations", "1", overrides=config)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("require explicitly configured PostgreSQL", invalid.stderr)
        self.assertNotIn(config["DB_PASSWORD"], invalid.stderr + invalid.stdout)

    def test_check_initializes_canonical_models_without_connecting(self):
        config = self.config()
        result = self.run_worker("check", overrides=config)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("database connection not attempted", result.stdout)
        self.assertNotIn(config["DB_PASSWORD"], result.stdout + result.stderr)
        from apps.recommendations.models import UserEmbedding
        from worker.services.recommendation_calculation import UserEmbedding as worker_model
        self.assertIs(worker_model, UserEmbedding)

    def test_check_can_verify_expected_target_without_connecting(self):
        config = self.config()
        config.update(
            {
                "TEAMUP_EXPECTED_DB_HOST": config["DB_HOST"],
                "TEAMUP_EXPECTED_DB_NAME": config["DB_NAME"],
                "TEAMUP_EXPECTED_DB_USER": config["DB_USER"],
            }
        )
        result = self.run_worker("check", "--verify-target", overrides=config)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("matches expected values", result.stdout)
        self.assertIn("database connection not attempted", result.stdout)

    def test_backend_startup_without_worker(self):
        env = os.environ.copy()
        env.update({"DJANGO_SETTINGS_MODULE": "config.settings", "DJANGO_SECRET_KEY": "local-test-only", "DB_ENGINE": "sqlite", "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": str(BACKEND_ROOT)})
        script = "import django,sys; django.setup(); assert not any(name == 'worker' or name.startswith('worker.') for name in sys.modules); assert 'sentence_transformers' not in sys.modules; print('backend startup isolated')"
        result = subprocess.run([sys.executable, "-c", script], cwd=BACKEND_ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backend startup isolated", result.stdout)


@skipUnless(connection.vendor == "postgresql", "Requires disposable local PostgreSQL")
class WorkerProcessTests(TransactionTestCase):
    def test_worker_publishes_from_its_own_directory(self):
        database = connection.settings_dict
        if database["HOST"] not in ("127.0.0.1", "localhost", "::1") or not str(database["NAME"]).startswith("test_"):
            self.skipTest("Requires a local disposable test database")
        from apps.recommendations.models import OrganizationRecommendationState
        from apps.users.models import Organization
        organization = Organization.objects.create(name="Worker process", slug="worker-process")
        env = {key: value for key, value in os.environ.items() if not key.startswith(("DB_", "DJANGO_", "TEAMUP_", "WORKER_"))}
        env.update({"DJANGO_SETTINGS_MODULE": "config.settings", "DJANGO_SECRET_KEY": "local-test-only", "DB_ENGINE": "postgresql", "DB_NAME": str(database["NAME"]), "DB_USER": database["USER"], "DB_PASSWORD": database["PASSWORD"], "DB_HOST": database["HOST"], "DB_PORT": str(database["PORT"]), "DB_SSLMODE": database.get("OPTIONS", {}).get("sslmode", ""), "TEAMUP_EMBEDDING_MODEL_REVISION": "a" * 40})
        result = subprocess.run([sys.executable, "-m", "worker", "recommendations", str(organization.pk)], cwd=WORKER_ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status=active", result.stdout)
        self.assertIsNotNone(OrganizationRecommendationState.objects.get(organization=organization).active_generation_id)
