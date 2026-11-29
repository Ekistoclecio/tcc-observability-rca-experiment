from __future__ import annotations

import unittest

from scripts.experiment.deployment.rewrite_image_prefix import rewrite_image_prefix


class RewriteImagePrefixTests(unittest.TestCase):
    def test_rewrites_rendered_application_images_and_preserves_external_images(self):
        manifest = """kind: Deployment
spec:
  template:
    spec:
      containers:
        - name: checkoutservice
          image: tcc-experiment-v2/checkoutservice:abc123
        - name: redis-cart
          image: docker.io/library/redis@sha256:deadbeef
"""
        result = rewrite_image_prefix(
            manifest, "registry.digitalocean.com/tcc/tcc-experiment-v2"
        )
        self.assertIn(
            "image: registry.digitalocean.com/tcc/tcc-experiment-v2/checkoutservice:abc123",
            result,
        )
        self.assertIn("image: docker.io/library/redis@sha256:deadbeef", result)
        self.assertNotIn("image: tcc-experiment-v2/", result)

    def test_empty_registry_prefix_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            rewrite_image_prefix("image: tcc-experiment-v2/frontend:abc\n", "///")


if __name__ == "__main__":
    unittest.main()
