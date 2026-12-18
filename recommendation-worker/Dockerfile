FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    TEAMUP_BACKEND_PATH=/opt/teamup/backend-app \
    DJANGO_SETTINGS_MODULE=config.settings \
    PYTHON_DOTENV_DISABLED=1 \
    HF_HOME=/cache/huggingface \
    HUGGINGFACE_HUB_CACHE=/cache/huggingface/hub \
    TRANSFORMERS_CACHE=/cache/huggingface/transformers

RUN apt-get update \
    && apt-get install --yes --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/teamup

COPY recommendation-worker/requirements.txt /tmp/worker-requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install --no-cache-dir -r /tmp/worker-requirements.txt \
    && rm /tmp/worker-requirements.txt

COPY --chown=10001:10001 backend-app /opt/teamup/backend-app
COPY --chown=10001:10001 recommendation-worker/worker /opt/teamup/recommendation-worker/worker

RUN useradd --uid 10001 --home-dir /home/teamup-worker --create-home teamup-worker \
    && mkdir -p /cache/huggingface \
    && chown -R 10001:10001 /cache/huggingface

USER 10001:10001
WORKDIR /opt/teamup/recommendation-worker

ENTRYPOINT ["python", "-m", "worker"]
CMD ["--help"]
