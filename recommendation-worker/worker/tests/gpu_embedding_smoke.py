import os
import sys
import unittest
from unittest.mock import patch

import numpy
import torch

from worker.services.embedding_provider import DIMENSIONS, MODEL_NAME, QwenEmbeddingProvider


EXPECTED_MODEL_NAME = "Qwen/Qwen3-Embedding-0.6B"
MODEL_REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
EXPECTED_DIMENSIONS = 1024


class WorkerGpuEmbeddingSmokeTest(unittest.TestCase):
    def test_worker_provider_generates_normalized_cuda_embeddings(self):
        configuration = {
            "TEAMUP_EMBEDDING_DEVICE": "cuda",
            "TEAMUP_EMBEDDING_MODEL_REVISION": MODEL_REVISION,
        }
        with patch.dict(os.environ, configuration):
            provider = QwenEmbeddingProvider()

            self.assertEqual(MODEL_NAME, EXPECTED_MODEL_NAME)
            self.assertEqual(provider.model_name, EXPECTED_MODEL_NAME)
            self.assertEqual(provider.revision, MODEL_REVISION)
            self.assertEqual(provider.requested_device, "cuda")
            self.assertEqual(provider.device, "cuda")
            self.assertEqual(DIMENSIONS, EXPECTED_DIMENSIONS)

            texts = [
                "A software engineering intern builds reliable Python services and collaborates with product teams.",
                "A community garden volunteer coordinates workshops on composting, native plants, and food access.",
            ]
            embeddings = numpy.asarray([provider.embed(text) for text in texts])

            self.assertEqual(embeddings.shape, (2, EXPECTED_DIMENSIONS))
            self.assertTrue(numpy.isfinite(embeddings).all())
            norms = numpy.linalg.norm(embeddings, axis=1)
            self.assertTrue((norms > 0).all())
            numpy.testing.assert_allclose(norms, numpy.ones(2), rtol=0, atol=2e-3)

            model_device = str(provider._model.device)
            parameter_device = str(next(provider._model.parameters()).device)
            self.assertTrue(model_device.startswith("cuda"), model_device)
            self.assertTrue(parameter_device.startswith("cuda"), parameter_device)
            self.assertTrue(torch.cuda.is_available())
            self.assertFalse(
                any(name == "django" or name.startswith("django.") for name in sys.modules)
            )
            self.assertNotIn("config.settings", sys.modules)

            print(
                "Worker GPU embedding smoke test passed: "
                f"model={EXPECTED_MODEL_NAME}, revision={provider.revision}, "
                f"dimensions={EXPECTED_DIMENSIONS}, requested_device={provider.requested_device}, "
                f"resolved_device={provider.device}, model_device={model_device}, "
                f"parameter_device={parameter_device}, "
                f"gpu={torch.cuda.get_device_name(torch.cuda.current_device())}, "
                f"torch={torch.__version__}, cuda_build={torch.version.cuda}, "
                f"shape={embeddings.shape}, finite=True, "
                f"vector_norms={[round(float(norm), 6) for norm in norms]}, "
                "normalized=True (absolute L2-norm tolerance=0.002)"
            )


if __name__ == "__main__":
    unittest.main()
