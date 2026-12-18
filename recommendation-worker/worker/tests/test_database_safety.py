import os
from unittest.mock import patch

from django.test import SimpleTestCase

from worker.database_safety import DatabaseTargetError, verify_database_target


EXPECTED = {
    "TEAMUP_EXPECTED_DB_HOST": "neon.example.test",
    "TEAMUP_EXPECTED_DB_NAME": "teamup",
    "TEAMUP_EXPECTED_DB_USER": "teamup_worker",
}
CONNECTION_SETTINGS = {
    "HOST": "neon.example.test",
    "NAME": "teamup",
    "USER": "teamup_worker",
}


class DatabaseTargetSafetyTests(SimpleTestCase):
    def verify_with(self, environment=None, connection_settings=None):
        verify_database_target(
            environment if environment is not None else EXPECTED,
            connection_settings
            if connection_settings is not None
            else CONNECTION_SETTINGS,
        )

    def test_missing_expected_host_fails_closed(self):
        environment = {**EXPECTED}
        del environment["TEAMUP_EXPECTED_DB_HOST"]
        with self.assertRaisesRegex(
            DatabaseTargetError, "TEAMUP_EXPECTED_DB_HOST"
        ):
            self.verify_with(environment)

    def test_missing_expected_database_name_fails_closed(self):
        environment = {**EXPECTED}
        del environment["TEAMUP_EXPECTED_DB_NAME"]
        with self.assertRaisesRegex(
            DatabaseTargetError, "TEAMUP_EXPECTED_DB_NAME"
        ):
            self.verify_with(environment)

    def test_missing_expected_database_user_fails_closed(self):
        environment = {**EXPECTED}
        del environment["TEAMUP_EXPECTED_DB_USER"]
        with self.assertRaisesRegex(
            DatabaseTargetError, "TEAMUP_EXPECTED_DB_USER"
        ):
            self.verify_with(environment)

    def test_matching_target_is_accepted(self):
        self.verify_with()

    def test_default_guard_reads_initialized_django_connection_settings(self):
        with (
            patch.dict(os.environ, EXPECTED, clear=False),
            patch("django.db.connections") as mocked_connections,
        ):
            mocked_connections["default"].settings_dict = CONNECTION_SETTINGS
            verify_database_target()
        mocked_connections.__getitem__.assert_any_call("default")

    def test_host_comparison_ignores_case_and_trailing_dot(self):
        settings = {**CONNECTION_SETTINGS, "HOST": "NEON.EXAMPLE.TEST."}
        self.verify_with(connection_settings=settings)

    def test_host_mismatch_is_rejected(self):
        settings = {**CONNECTION_SETTINGS, "HOST": "other.example.test"}
        with self.assertRaisesRegex(DatabaseTargetError, "TEAMUP_EXPECTED_DB_HOST"):
            self.verify_with(connection_settings=settings)

    def test_database_mismatch_is_rejected(self):
        settings = {**CONNECTION_SETTINGS, "NAME": "other_database"}
        with self.assertRaisesRegex(DatabaseTargetError, "TEAMUP_EXPECTED_DB_NAME"):
            self.verify_with(connection_settings=settings)

    def test_user_mismatch_is_rejected(self):
        settings = {**CONNECTION_SETTINGS, "USER": "another_role"}
        with self.assertRaisesRegex(DatabaseTargetError, "TEAMUP_EXPECTED_DB_USER"):
            self.verify_with(connection_settings=settings)

    def test_cli_guards_each_mutating_operation_before_dispatch(self):
        from worker import __main__ as worker_main

        operations = (
            ("embeddings",),
            ("recommendations", "1"),
            ("bootstrap-states",),
            ("recover", "1", "2"),
        )
        for args in operations:
            events = []
            with self.subTest(operation=args[0]):
                with (
                    patch.object(
                        worker_main,
                        "initialize",
                        return_value=(object(), 500),
                    ),
                    patch.object(
                        worker_main,
                        "verify_database_target",
                        side_effect=lambda: events.append("guard"),
                    ),
                    patch(
                        "django.core.management.call_command",
                        side_effect=lambda *a, **kw: events.append("command"),
                    ),
                ):
                    self.assertEqual(worker_main.main(args), 0)
                self.assertEqual(events, ["guard", "command"])

    def test_check_does_not_require_or_run_write_guard(self):
        from worker import __main__ as worker_main

        provider = type(
            "Provider",
            (),
            {"model_name": "model", "model_version": "version"},
        )()
        with (
            patch.object(
                worker_main,
                "initialize",
                return_value=(provider, 500),
            ),
            patch.object(worker_main, "verify_database_target") as guard,
        ):
            self.assertEqual(worker_main.main(("check",)), 0)
        guard.assert_not_called()

    def test_verify_target_check_uses_guard(self):
        from worker import __main__ as worker_main

        provider = type(
            "Provider",
            (),
            {"model_name": "model", "model_version": "version"},
        )()
        with (
            patch.object(
                worker_main,
                "initialize",
                return_value=(provider, 500),
            ),
            patch.object(worker_main, "verify_database_target") as guard,
        ):
            self.assertEqual(worker_main.main(("check", "--verify-target")), 0)
        guard.assert_called_once_with()
