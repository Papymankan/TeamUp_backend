import math
import os
import re
from numbers import Real

from .semantic_text import TEXT_VERSION


MODEL_NAME = "Qwen/Qwen3-Embedding-0.6B"
DIMENSIONS = 1024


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

    def embed(self, text):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(MODEL_NAME, revision=self.revision, device="cpu", trust_remote_code=False)
        tokens = self._model.tokenizer(text, truncation=False, add_special_tokens=True)["input_ids"]
        if len(tokens) > self._model.max_seq_length:
            raise ValueError("Semantic text exceeds the model token limit")
        return validate_vector(self._model.encode(text, normalize_embeddings=True))
