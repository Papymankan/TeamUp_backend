import os


class DatabaseTargetError(Exception):
    pass


def _normalize_host(value):
    return str(value or "").strip().rstrip(".").casefold()


def verify_database_target(environ=None, connection_settings=None):
    environment = os.environ if environ is None else environ
    expected_names = (
        "TEAMUP_EXPECTED_DB_HOST",
        "TEAMUP_EXPECTED_DB_NAME",
        "TEAMUP_EXPECTED_DB_USER",
    )
    missing = [
        name
        for name in expected_names
        if not str(environment.get(name, "") or "").strip()
    ]
    if missing:
        raise DatabaseTargetError(
            "Missing required database target setting(s): "
            + ", ".join(missing)
        )

    if connection_settings is None:
        from django.db import connections

        connection_settings = connections["default"].settings_dict

    actual_values = {
        "TEAMUP_EXPECTED_DB_HOST": connection_settings.get("HOST"),
        "TEAMUP_EXPECTED_DB_NAME": connection_settings.get("NAME"),
        "TEAMUP_EXPECTED_DB_USER": connection_settings.get("USER"),
    }
    mismatched = []
    for name in expected_names:
        expected = environment[name].strip()
        actual = actual_values[name]
        if name == "TEAMUP_EXPECTED_DB_HOST":
            matches = _normalize_host(actual) == _normalize_host(expected)
        else:
            matches = str(actual or "").strip() == expected
        if not matches:
            mismatched.append(name)

    if mismatched:
        raise DatabaseTargetError(
            "Configured database target does not match expected setting(s): "
            + ", ".join(mismatched)
        )
