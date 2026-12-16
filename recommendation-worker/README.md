# TeamUp recommendation worker

This project runs embeddings and recommendation generation as a separate manual process. It never starts Django's web server and must not be invoked in a Wasmer HTTP request. The sibling `backend-app` remains the sole owner of models, migrations, business rules and change tracking. The worker adds the canonical backend directory to Python's import path, initializes Django with `config.settings`, and imports the same model classes and revision service. No model definitions or migrations are duplicated. Set `TEAMUP_BACKEND_PATH` to the backend project directory if it is not the default sibling. Both projects must use compatible code revisions and the same schema.

## Setup

From PowerShell in `recommendation-worker`:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m worker --help
```

The worker dependency file includes Django, PostgreSQL/pgvector, the canonical backend's Django application dependencies and `sentence-transformers` (which installs PyTorch). Backend deployment continues to use `backend-app/requirements.txt`, including pgvector because the backend owns vector models; it does not require sentence-transformers or PyTorch. `backend-app/requirements-embeddings.txt` is a legacy optional development list and is not used by the worker or web deployment.

## Configuration

Set the variables shown in `.env.example` explicitly in the process environment; the worker does not automatically load that file and disables loading the backend's `.env`. The model name comes from the existing provider; the revision must be the same immutable commit used for stored embeddings. `DJANGO_SETTINGS_MODULE` defaults to `config.settings`; `WORKER_BATCH_SIZE` defaults to 500, and each generation operation can override it. `--log-level` controls CLI logging. Do not commit actual `.env` files, passwords, tokens, connection URLs or production settings.

For a **disposable local PostgreSQL database**, after replacing the placeholders and applying the backend's existing migrations through the backend's normal local setup:

```powershell
$env:DJANGO_SECRET_KEY = 'local-only-placeholder'
$env:DB_ENGINE = 'postgresql'
$env:DB_NAME = 'teamup_local'
$env:DB_USER = 'teamup_worker'
$env:DB_PASSWORD = 'local-password-placeholder'
$env:DB_HOST = '127.0.0.1'
$env:DB_PORT = '5432'
$env:DB_SSLMODE = 'prefer'
$env:TEAMUP_EMBEDDING_MODEL_REVISION = '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
python -m worker check
```

`check` validates configuration and Django initialization without connecting to the database. Every CLI operation requires explicit PostgreSQL variables and rejects SQLite, missing values, invalid ports and settings that do not match the supplied connection. `DB_PASSWORD` and `DB_SSLMODE` must be present but may be empty. Tests explicitly select disposable SQLite or PostgreSQL through the test harness rather than the operational CLI. Local, staging and production use the same interface with separately provisioned, explicitly selected databases and credentials; verify the target before any writing operation.

## Operations

These commands write to the configured database. Verify the target before running them:

```powershell
python -m worker embeddings --entity both --dirty-only --limit 10 --batch-size 100
python -m worker recommendations 1 --batch-size 500
python -m worker recommendations 1 --force
python -m worker recover 1 42
```

Embedding generation may download the Qwen model and requires significant CPU, memory and disk. Generate needed embeddings before building recommendations. Missing or invalid embeddings prevent publishing. Recovery requires the organization and generation IDs; verify that the old process has stopped first. A recovered build cannot later activate. The explicit `worker.services.publishing.cleanup_superseded_generations` service can retain at least one previous generation; no cleanup or scheduling runs automatically.

Bootstrap creates missing entity state without overwriting embeddings, and the generation service captures and rechecks organization revision. Publishing atomically switches generation status, pointer and processed revision. Existing eligibility, cosine, independent top-30 ranking and concurrency rules remain the same. The backend README under `apps/recommendations` documents their details.

## Database privileges

Use separate backend and worker credentials. The worker reads users, profiles, organizations, majors, portfolios, skills, interests, opportunities, applications, embeddings and recommendation state. It writes embedding tables, recommendation and generation tables, and recommendation state; bootstrap also creates missing state rows. PostgreSQL row locks during embedding generation require appropriate lock privileges on user and opportunity rows. Provision the narrowest practical table, column and sequence privileges after reviewing the deployed schema; do not grant authentication-token access. Worker queries avoid loading user password hashes. Role and grant creation is outside this project.

## Tests

From the worker directory, use the backend path and an isolated database. For a local SQLite test run:

```powershell
$env:PYTHONPATH = (Resolve-Path ..\backend-app).Path
$env:DJANGO_SETTINGS_MODULE = 'config.settings'
$env:DJANGO_SECRET_KEY = 'local-test-only'
$env:DJANGO_DEBUG = 'true'
$env:DB_ENGINE = 'sqlite'
$env:PYTHON_DOTENV_DISABLED = '1'
python -c "import django; django.setup(); from django.conf import settings; settings.DATABASES['default']['NAME']=':memory:'; settings.DATABASES['default']['TEST']['NAME']=':memory:'; from django.core.management import call_command; call_command('test','worker.tests','apps.recommendations.test_change_tracking')"
```

SQLite skips PostgreSQL locking tests. Run the same test labels against a disposable PostgreSQL instance with explicitly configured connection variables to exercise independent-connection concurrency tests. Never use Neon or another shared database as a test database.
