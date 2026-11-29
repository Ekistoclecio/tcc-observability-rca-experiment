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

    def test_rewrites_registry_pull_secret_placeholder(self):
        manifest = """kind: ServiceAccount
metadata:
  name: adservice
imagePullSecrets:
- name: EXPERIMENT_REGISTRY_PULL_SECRET
---
kind: ServiceAccount
metadata:
  name: frontend
imagePullSecrets:
- name: EXPERIMENT_REGISTRY_PULL_SECRET
"""
        result = rewrite_image_prefix(
            manifest,
            "registry.digitalocean.com/tcc/tcc-experiment-v2",
            "registry-tcc-example",
        )
        self.assertEqual(result.count("- name: registry-tcc-example"), 2)
        self.assertNotIn("EXPERIMENT_REGISTRY_PULL_SECRET", result)

    def test_empty_registry_pull_secret_name_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "pull-secret name must not be empty"):
            rewrite_image_prefix("manifest", "registry.digitalocean.com/tcc", "  ")

    def test_missing_registry_pull_secret_placeholder_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "placeholder not found"):
            rewrite_image_prefix("kind: ServiceAccount\n", "registry.digitalocean.com/tcc", "secret")


if __name__ == "__main__":
    unittest.main()
