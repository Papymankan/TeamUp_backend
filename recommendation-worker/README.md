# TeamUp recommendation worker

This project runs embeddings and recommendation generation as a separate manual process on the developer's local machine. It is not deployed to Wasmer and must never be invoked in a Wasmer HTTP request. Wasmer hosts only the backend API. The sibling `backend-app` remains the sole owner of models, migrations, business rules and change tracking. The worker adds the canonical backend directory to Python's import path, initializes Django with `config.settings`, and imports the same model classes and revision service. No model definitions or migrations are duplicated. Set `TEAMUP_BACKEND_PATH` to the backend project directory if it is not the default sibling. Both projects must use compatible code revisions and the same schema.

## Setup

From PowerShell in `recommendation-worker`:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m worker --help
```

The worker dependency file includes Django, PostgreSQL/pgvector, the canonical backend's Django application dependencies and `sentence-transformers` (which installs PyTorch). Backend deployment continues to use `backend-app/requirements.txt`, including pgvector because the backend owns vector models; it does not require sentence-transformers or PyTorch. `backend-app/requirements-embeddings.txt` is a legacy optional development list and is not used by the worker or web deployment.

## Container packaging

The production image is built from the repository root so it can include both the worker and the canonical sibling backend:

```powershell
docker build -f recommendation-worker/Dockerfile -t teamup-recommendation-worker .
```

The image uses Python 3.13, a non-root runtime user, and the existing `python -m worker` CLI. It does not download the embedding model at build time. The default container command is `python -m worker --help`, so an ordinary container start is safe and does not connect to a database or generate embeddings.

Run the safe configuration check with disposable placeholder values:

```powershell
docker run --rm `
  -e DJANGO_SECRET_KEY=disposable-placeholder `
  -e DB_ENGINE=postgresql `
  -e DB_NAME=disposable-placeholder `
  -e DB_USER=disposable-placeholder `
  -e DB_PASSWORD=disposable-placeholder `
  -e DB_HOST=127.0.0.1 `
  -e DB_PORT=5432 `
  -e DB_SSLMODE=require `
  -e TEAMUP_EMBEDDING_MODEL_REVISION=97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3 `
  teamup-recommendation-worker check
```

This only initializes Django and validates configuration. It does not connect to the database.

### Runtime commands

Container arguments are appended to `python -m worker`:

```powershell
docker run --rm --env-file <worker-env-file> teamup-recommendation-worker embeddings --entity both --dirty-only --batch-size 500
docker run --rm --env-file <worker-env-file> teamup-recommendation-worker recommendations 1 --batch-size 500
docker run --rm --env-file <worker-env-file> teamup-recommendation-worker recover 1 42
```

The embedding and recommendation commands write to the configured PostgreSQL database. `recover` writes status metadata and must only be used after confirming that the abandoned worker process has stopped. Verify each target database and credential before using a writing command.

### Model cache

Mount persistent storage at `/cache/huggingface` to preserve model downloads across container runs:

```powershell
docker run --rm `
  --mount type=volume,source=teamup-huggingface-cache,target=/cache/huggingface `
  --env-file <worker-env-file> `
  teamup-recommendation-worker check
```

The image sets `HF_HOME`, `HUGGINGFACE_HUB_CACHE`, and `TRANSFORMERS_CACHE` under that directory. The cache volume must be writable by runtime UID/GID `10001:10001`. Initial model download requires outbound HTTPS access to Hugging Face. No model is downloaded during image build.

### Container versus scheduler

The container is one-shot by default unless an external scheduler or service invokes the CLI. It is not a long-running HTTP service and does not include a scheduler. Treat `embeddings` and `recommendations` as explicit jobs, not as persistent server processes.

## Configuration

### GPU device selection

Set `TEAMUP_EMBEDDING_DEVICE` to:

- `auto` — use CUDA when PyTorch reports CUDA available; otherwise use CPU.
- `cuda` — require CUDA and fail with a diagnostic if CUDA or PyTorch is unavailable.
- `cpu` — always use CPU and do not import PyTorch for device resolution.

The default is `auto`. Device resolution occurs while constructing the provider and never loads the embedding model. The model itself remains lazy and is downloaded/loaded only on the first embedding call.

When CUDA is selected, sentence-transformers receives `device="cuda"`. CUDA and device diagnostics are logged to worker standard logging. Configuration and CUDA failures do not print database credentials or connection strings.

### PyTorch and sentence-transformers installation

Use a Python 3.12 virtual environment. Select the appropriate NVIDIA/CUDA-enabled PyTorch command on the official PyTorch local-installation selector for the installed Windows NVIDIA driver, instead of assuming a CUDA wheel version. For example, after copying a CUDA-enabled command from that official selector:

```powershell
python -m pip install --upgrade pip
# Install the PyTorch command selected for Python 3.12 + Windows + CUDA.
python -m pip install -r requirements.txt
python -c "import torch; print(torch.__version__); print(torch.version.cuda); print(torch.cuda.is_available())"
python -m pip show sentence-transformers torch transformers
```

Do not install CPU-only PyTorch if CUDA inference is desired. Installing `sentence-transformers` from `requirements.txt` must reuse the already-installed CUDA PyTorch build rather than replacing it.

### Container environment variables

| Variable | Purpose |
|---|---|
| `DJANGO_SECRET_KEY` | Django initialization secret; inject a deployment-specific value through the container platform secret manager. |
| `DJANGO_SETTINGS_MODULE` | Defaults to `config.settings`; the image sets this explicitly. |
| `DB_ENGINE` | Must be `postgresql`. |
| `DB_NAME` | PostgreSQL database name. |
| `DB_USER` | Dedicated worker database role. |
| `DB_PASSWORD` | Worker database password; inject securely and never build it into the image. |
| `DB_HOST` | PostgreSQL host or hostname. |
| `DB_PORT` | PostgreSQL TCP port, normally `5432`. |
| `DB_SSLMODE` | PostgreSQL SSL mode. Production Neon/managed PostgreSQL deployments should use `require` or the provider-required equivalent. |
| `TEAMUP_EXPECTED_DB_HOST` | Required for mutating CLI commands; expected configured PostgreSQL hostname. |
| `TEAMUP_EXPECTED_DB_NAME` | Required for mutating CLI commands; expected database name. |
| `TEAMUP_EXPECTED_DB_USER` | Required for mutating CLI commands; expected database role. |
| `TEAMUP_EMBEDDING_MODEL_REVISION` | Must be the immutable 40-character revision `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`. |
| `WORKER_BATCH_SIZE` | Default batch size, default `500`; each operation can override it. |
| `TEAMUP_BACKEND_PATH` | Backend source directory; the image sets `/opt/teamup/backend-app`. |
| `HF_HOME` | Hugging Face cache root; the image sets `/cache/huggingface`. |
| `HUGGINGFACE_HUB_CACHE` | Download cache directory; the image sets `/cache/huggingface/hub`. |
| `TRANSFORMERS_CACHE` | Transformers cache directory; the image sets `/cache/huggingface/transformers`. |

Do not copy an actual `.env` file into the container. The worker disables backend `.env` loading and requires explicit PostgreSQL and Django configuration.

### Database target safeguard

Every mutating `python -m worker` command verifies the initialized Django `default` connection settings against all three explicit `TEAMUP_EXPECTED_DB_*` values before dispatching the database operation. The host comparison is case-insensitive and ignores a trailing dot; database and role comparisons are exact. Missing values or any mismatch fail closed and identify the mismatched setting name only. The guard reads Django's initialized `connections["default"].settings_dict`; it does not infer the expected target from `DB_*` environment values and does not use a Neon proxy's internal server IP.

The guarded commands are `embeddings`, `recommendations`, `bootstrap-states`, and `recover`. Ordinary `check` remains usable without the expected-target variables. Use `check --verify-target` for an explicit preflight; it validates the configured Django target and does not open a database connection. The mutating command repeats the same guard immediately before dispatch.

From PowerShell in `recommendation-worker`, set the expected values independently from the worker connection configuration. Use placeholders here and inject real settings only into your local process; never commit production credentials, passwords, connection strings, or actual secrets:

```powershell
$env:TEAMUP_EXPECTED_DB_HOST = '<expected Neon endpoint hostname>'
$env:TEAMUP_EXPECTED_DB_NAME = '<expected database name>'
$env:TEAMUP_EXPECTED_DB_USER = '<expected worker role>'
python -m worker check --verify-target
$organizationId = 123 # Replace with the organization you intend to process.
python -m worker recommendations $organizationId
```

The preflight compares the expected values to Django's configured host, database name, and role; it does not prove which server a hostname resolves to or make a network connection. Review the configured host and expected branch independently before running a write command. `check --verify-target` prints no credentials or target values.

### Database connectivity

Use a dedicated worker role, TLS-compatible PostgreSQL settings, and provider-issued database host credentials. The worker requires:

- Read access to users, profiles, organizations, majors, portfolios, skills, interests, opportunities, applications, embeddings, and recommendation state.
- Write access to embedding, recommendation, generation, and state tables.
- PostgreSQL sequence access for Django-generated IDs.
- No write or row-lock privileges on application source tables. Worker coordination locks recommendation-state and generation rows only.

The role should not receive authentication-token access or broader application privileges than required.

### CPU, memory, and storage

CPU inference for `Qwen/Qwen3-Embedding-0.6B` is expected to require significant memory and temporary storage in addition to the Python/PyTorch image. Provision at least:

- One CPU allocation suitable for the selected deployment runtime.
- Enough memory for PyTorch, the 1024-dimensional model, Django, and PostgreSQL connections.
- A persistent cache mount at `/cache/huggingface`.
- Writable temporary and cache storage.

Exact resource sizing should be measured before scheduling; it is not claimed by this packaging phase.

Initial model download requires outbound HTTPS network access to Hugging Face. Runtime inference can use the mounted cache after the model is available. The image build itself performs no model download.

### Inference and entity batching

The existing `--batch-size` option controls Django database iteration and command batching. It does not pass a model inference batch size to `SentenceTransformer.encode()`. The provider currently encodes one semantic text per embedding call.

With 8 GB of VRAM, a conservative initial database batch size is 100, while the model remains lazily loaded and inference remains one text at a time. This leaves VRAM primarily for model weights and avoids changing the existing embedding algorithm. If a future model-level batching mode is considered, it should be a separate explicit option and must be load-tested against the local GPU.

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

### Initial recommendation-state preflight

`bootstrap-states` requires source writes to be quiesced. Before the first worker run on an existing database, stop application writes and other worker jobs targeting that database, then initialize the recommendation-state rows:

```powershell
python -m worker bootstrap-states --confirm-source-writes-quiesced --batch-size 500
```

This preflight writes only recommendation-state tables. It does not update source tables or run migrations. The confirmation flag is an operator attestation; it does not pause or detect application writes. Do not run it against a database receiving source writes. Worker embedding and recommendation commands fail closed when required state rows are missing; rerun the preflight during a source-write pause to repair them.

New Users and Opportunities receive state rows through the existing change-tracking signals. New Organizations also receive an OrganizationRecommendationState. The one-time preflight initializes rows for existing entities, including users without an organization.

Embedding generation may download the Qwen model and requires significant CPU, memory and disk. Generate needed embeddings before building recommendations. Missing or invalid embeddings prevent publishing. Recovery requires the organization and generation IDs; verify that the old process has stopped first. A recovered build cannot later activate. The explicit `worker.services.publishing.cleanup_superseded_generations` service can retain at least one previous generation; no cleanup or scheduling runs automatically.

Bootstrap creates missing entity state without overwriting embeddings, and the generation service captures and rechecks organization revision. Publishing atomically switches generation status, pointer and processed revision. Existing eligibility, cosine, independent top-30 ranking and concurrency rules remain the same. The backend README under `apps/recommendations` documents their details.

## Database privileges

Use separate backend and worker credentials. The worker reads users, profiles, organizations, majors, portfolios, skills, interests, opportunities, applications, embeddings and recommendation state. It writes embedding tables, recommendation and generation tables, and recommendation state. It does not lock or modify application source rows. Provision the narrowest practical table and sequence privileges after reviewing the deployed schema; do not grant authentication-token access. Worker queries avoid loading user password hashes. Role and grant creation is outside this project.

## Tests

### Local CUDA embedding smoke test

This standalone test calls `QwenEmbeddingProvider` directly and does not initialize Django, load database configuration, connect to PostgreSQL, or write to a database. It explicitly requires CUDA and uses the immutable model revision configured for TeamUp. Run it from the worker directory:

```powershell
$env:TEAMUP_EMBEDDING_DEVICE = 'cuda'
$env:TEAMUP_EMBEDDING_MODEL_REVISION = '97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3'
.\.venv\Scripts\python.exe -m unittest worker.tests.gpu_embedding_smoke -v
```

The test checks two English texts, output shape, finite and non-zero values, unit-length normalization, and both the loaded model and its parameters on CUDA. It prints the selected GPU and effective model/device diagnostics.

Run the database-free opportunity HTML/canonical-text tests from the worker directory:

```powershell
python -m unittest worker.tests.test_semantic_text -v
```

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
