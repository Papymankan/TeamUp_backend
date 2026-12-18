import math
import os
import re
import logging
import importlib
from numbers import Real

from .semantic_text import TEXT_VERSION


MODEL_NAME = "Qwen/Qwen3-Embedding-0.6B"
DIMENSIONS = 1024
VALID_DEVICES = {"auto", "cuda", "cpu"}
logger = logging.getLogger(__name__)


def validate_vector(vector):
    try:
        values = list(vector)
        if len(values) != DIMENSIONS or any(isinstance(value, bool) or not isinstance(value, Real) for value in values):
            raise ValueError("Embedding must contain exactly 1024 numeric values")
        values = [float(value) for value in values]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Embedding must contain exactly 1024 numeric values") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError("Embedding contains non-finite values")
    return values


class QwenEmbeddingProvider:
    model_name = MODEL_NAME

    def __init__(self, revision=None):
        self.revision = revision or os.environ.get("TEAMUP_EMBEDDING_MODEL_REVISION", "")
        if not re.fullmatch(r"[0-9a-f]{40}", self.revision):
            raise ValueError("TEAMUP_EMBEDDING_MODEL_REVISION must be a 40-character model commit hash")
        self.model_version = f"{self.revision}:{TEXT_VERSION}:normalized"
        self._model = None
        self.requested_device = os.environ.get("TEAMUP_EMBEDDING_DEVICE", "auto").strip().lower()
        if self.requested_device not in VALID_DEVICES:
            raise ValueError(
                "TEAMUP_EMBEDDING_DEVICE must be one of: auto, cuda, cpu"
            )
        self.device = self._resolve_device()

    @staticmethod
    def _cuda_diagnostics(torch_module):
        try:
            count = torch_module.cuda.device_count()
            names = [
                torch_module.cuda.get_device_name(index)
                for index in range(count)
            ]
            return (
                f"torch={torch_module.__version__}, "
                f"cuda_build={torch_module.version.cuda or 'none'}, "
                f"cuda_available={torch_module.cuda.is_available()}, "
                f"device_count={count}, devices={names}"
            )
        except Exception as exc:
            return f"CUDA diagnostics unavailable ({type(exc).__name__})"

    def _resolve_device(self):
        if self.requested_device == "cpu":
            logger.info("Embedding device=cpu (explicit CPU requested)")
            return "cpu"

        try:
            torch_module = importlib.import_module("torch")
        except ImportError:
            if self.requested_device == "cuda":
                raise ValueError(
                    "TEAMUP_EMBEDDING_DEVICE=cuda was requested, but PyTorch is not installed"
                )
            logger.warning(
                "Embedding device=cpu; PyTorch is not installed, CUDA unavailable"
            )
            return "cpu"

        cuda_available = bool(torch_module.cuda.is_available())
        diagnostics = self._cuda_diagnostics(torch_module)
        if cuda_available:
            logger.info("Embedding device=cuda; %s", diagnostics)
            return "cuda"
        if self.requested_device == "cuda":
            raise ValueError(
                "TEAMUP_EMBEDDING_DEVICE=cuda was requested, but CUDA is unavailable "
                f"({diagnostics})"
            )
        logger.warning("Embedding device=cpu; CUDA unavailable; %s", diagnostics)
        return "cpu"

    def embed(self, text):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            try:
                self._model = SentenceTransformer(
                    MODEL_NAME,
                    revision=self.revision,
                    device=self.device,
                    trust_remote_code=False,
                )
            except RuntimeError as exc:
                if self.device == "cuda" and "out of memory" in str(exc).lower():
                    raise RuntimeError(
                        "CUDA out of memory while loading the embedding model; "
                        "close GPU processes or use CPU"
                    ) from exc
                raise
        tokens = self._model.tokenizer(text, truncation=False, add_special_tokens=True)["input_ids"]
        if len(tokens) > self._model.max_seq_length:
            raise ValueError("Semantic text exceeds the model token limit")
        try:
            return validate_vector(
                self._model.encode(text, normalize_embeddings=True)
            )
        except RuntimeError as exc:
            if self.device == "cuda" and "out of memory" in str(exc).lower():
                raise RuntimeError(
                    "CUDA out of memory during embedding inference; "
                    "close GPU processes or use TEAMUP_EMBEDDING_DEVICE=cpu"
                ) from exc
            raise
