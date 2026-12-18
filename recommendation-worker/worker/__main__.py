import argparse
import logging
import os
import sys
from pathlib import Path

from worker.database_safety import DatabaseTargetError, verify_database_target


class WorkerConfigError(Exception):
    pass


def parser():
    root = argparse.ArgumentParser(description="TeamUp independent recommendation worker")
    root.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    commands = root.add_subparsers(dest="operation", required=True)
    check = commands.add_parser("check", help="Validate configuration without connecting to the database")
    check.add_argument(
        "--verify-target",
        action="store_true",
        help="Verify configured database target against TEAMUP_EXPECTED_DB_* values",
    )
    embeddings = commands.add_parser("embeddings", help="Generate embeddings")
    embeddings.add_argument("--entity", choices=("users", "opportunities", "both"), default="both")
    embeddings.add_argument("--dirty-only", action="store_true")
    embeddings.add_argument("--limit", type=int)
    embeddings.add_argument("--batch-size", type=int)
    recommendations = commands.add_parser("recommendations", help="Build recommendations for one organization")
    recommendations.add_argument("organization_id", type=int)
    recommendations.add_argument("--force", action="store_true")
    recommendations.add_argument("--batch-size", type=int)
    recover = commands.add_parser("recover", help="Mark an abandoned build failed")
    recover.add_argument("organization_id", type=int)
    recover.add_argument("generation_id", type=int)
    bootstrap = commands.add_parser(
        "bootstrap-states",
        help="Initialize recommendation state while source writes are quiesced",
    )
    bootstrap.add_argument("--confirm-source-writes-quiesced", action="store_true")
    bootstrap.add_argument("--batch-size", type=int)
    return root


def initialize():
    required = ("DJANGO_SECRET_KEY", "DB_ENGINE", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_SSLMODE", "TEAMUP_EMBEDDING_MODEL_REVISION")
    missing = [name for name in required if name not in os.environ or (name not in ("DB_PASSWORD", "DB_SSLMODE") and not os.environ[name].strip())]
    if missing:
        raise WorkerConfigError("Missing explicit environment configuration: " + ", ".join(missing))
    if os.environ["DB_ENGINE"].strip().lower() != "postgresql":
        raise WorkerConfigError("Worker operations require explicitly configured PostgreSQL")
    try:
        port = int(os.environ["DB_PORT"])
        batch_size = int(os.environ.get("WORKER_BATCH_SIZE", "500"))
    except ValueError as exc:
        raise WorkerConfigError("DB_PORT and WORKER_BATCH_SIZE must be integers") from exc
    if not 1 <= port <= 65535 or batch_size < 1:
        raise WorkerConfigError("Invalid DB_PORT or WORKER_BATCH_SIZE")
    backend = Path(os.environ.get("TEAMUP_BACKEND_PATH", Path(__file__).resolve().parents[2] / "backend-app")).resolve()
    if not (backend / "manage.py").is_file():
        raise WorkerConfigError("TEAMUP_BACKEND_PATH must point to the canonical backend project")
    sys.path.insert(0, str(backend))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    import django
    django.setup()
    from django.conf import settings
    database = settings.DATABASES["default"]
    expected = {"NAME": os.environ["DB_NAME"], "USER": os.environ["DB_USER"], "PASSWORD": os.environ["DB_PASSWORD"], "HOST": os.environ["DB_HOST"], "PORT": os.environ["DB_PORT"]}
    if database["ENGINE"] != "django.db.backends.postgresql" or any(str(database[key]) != value for key, value in expected.items()) or database.get("OPTIONS", {}).get("sslmode", "") != os.environ["DB_SSLMODE"].strip():
        raise WorkerConfigError("Django database settings do not match the explicitly configured worker database")
    from worker.services.embedding_provider import QwenEmbeddingProvider
    try:
        provider = QwenEmbeddingProvider()
    except ValueError as exc:
        raise WorkerConfigError("Invalid immutable embedding model revision") from exc
    return provider, batch_size


def main(argv=None):
    args = parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level))
    try:
        provider, default_batch_size = initialize()
        if args.operation == "check":
            if args.verify_target:
                verify_database_target()
                print(
                    "Configured database target matches expected values; "
                    "database connection not attempted; "
                    f"model={provider.model_name} version={provider.model_version}"
                )
                return 0
            print(f"Configuration valid; database connection not attempted; model={provider.model_name} version={provider.model_version}")
            return 0
        verify_database_target()
        from django.core.management import call_command
        if args.operation == "embeddings":
            from worker.commands.generate_embeddings import Command
            call_command(Command(), entity=args.entity, dirty_only=args.dirty_only, limit=args.limit, batch_size=args.batch_size if args.batch_size is not None else default_batch_size)
        elif args.operation == "recommendations":
            from worker.commands.generate_recommendations import Command
            call_command(Command(), args.organization_id, force=args.force, batch_size=args.batch_size if args.batch_size is not None else default_batch_size)
        elif args.operation == "bootstrap-states":
            from worker.commands.bootstrap_states import Command
            call_command(
                Command(),
                confirm_source_writes_quiesced=args.confirm_source_writes_quiesced,
                batch_size=args.batch_size if args.batch_size is not None else default_batch_size,
            )
        else:
            from worker.commands.generate_recommendations import Command
            call_command(Command(), args.organization_id, recover_building=args.generation_id)
        return 0
    except Exception as exc:
        from django.core.management.base import CommandError
        if isinstance(exc, (WorkerConfigError, DatabaseTargetError, CommandError)):
            print(f"Worker error: {exc}", file=sys.stderr)
        else:
            print(f"Worker error: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
