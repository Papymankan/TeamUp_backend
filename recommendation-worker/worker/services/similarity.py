import math

from .embedding_provider import validate_vector


def normalize_vector(vector):
    values = validate_vector(vector)
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("Embedding must have a finite, nonzero norm")
    return tuple(value / norm for value in values)


def normalized_similarity(left, right):
    score = math.fsum(first * second for first, second in zip(left, right))
    if not math.isfinite(score) or score < -1.000000000001 or score > 1.000000000001:
        raise ValueError("Invalid cosine similarity")
    return max(-1.0, min(1.0, score))


def cosine_similarity(left, right):
    return normalized_similarity(normalize_vector(left), normalize_vector(right))
