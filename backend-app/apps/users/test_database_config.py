import os
import runpy
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch


SETTINGS_PATH = Path(__file__).resolve().parents[2] / "config" / "settings.py"


class DatabaseTemplateConfigurationTests(TestCase):
    def load_settings(self, environment):
        with patch.dict(
            os.environ,
            {"DJANGO_SECRET_KEY": "test-secret-key", **environment},
            clear=True,
        ):
            with patch("dotenv.load_dotenv"):
                return runpy.run_path(str(SETTINGS_PATH))

    def test_postgresql_uses_optional_database_test_template(self):
        settings = self.load_settings(
            {
                "DB_ENGINE": "postgresql",
                "DB_NAME": "teamup_local",
                "DB_USER": "teamup_test",
                "DB_PASSWORD": "test-password",
                "DB_HOST": "127.0.0.1",
                "DB_PORT": "5432",
                "DB_SSLMODE": "prefer",
                "DB_TEST_TEMPLATE": "teamup_template",
            }
        )

        database = settings["DATABASES"]["default"]
        self.assertEqual(database["TEST"], {"TEMPLATE": "teamup_template"})
        self.assertEqual(
            {
                key: database[key]
                for key in (
                    "ENGINE",
                    "NAME",
                    "USER",
                    "PASSWORD",
                    "HOST",
                    "PORT",
                    "OPTIONS",
                )
            },
            {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": "teamup_local",
                "USER": "teamup_test",
                "PASSWORD": "test-password",
                "HOST": "127.0.0.1",
                "PORT": "5432",
                "OPTIONS": {"sslmode": "prefer"},
            },
        )
        self.assertNotIn("PASSWORD", database["TEST"])

    def test_postgresql_without_template_preserves_existing_configuration(self):
        settings = self.load_settings(
            {
                "DB_ENGINE": "postgresql",
                "DB_NAME": "teamup_local",
                "DB_USER": "teamup_test",
                "DB_PASSWORD": "test-password",
                "DB_HOST": "localhost",
                "DB_PORT": "5432",
            }
        )

        self.assertEqual(
            settings["DATABASES"]["default"],
            {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": "teamup_local",
                "USER": "teamup_test",
                "PASSWORD": "test-password",
                "HOST": "localhost",
                "PORT": "5432",
                "OPTIONS": {},
            },
        )

    def test_sqlite_ignores_database_test_template(self):
        settings = self.load_settings(
            {"DB_ENGINE": "sqlite", "DB_TEST_TEMPLATE": "teamup_template"}
        )

        self.assertEqual(
            settings["DATABASES"]["default"],
            {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": SETTINGS_PATH.parents[1] / "db.sqlite3",
            },
        )
