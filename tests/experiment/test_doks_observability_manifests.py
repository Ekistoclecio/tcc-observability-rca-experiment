from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _kubectl() -> str | None:
    configured = os.environ.get("KUBECTL_BIN")
    if configured and Path(configured).is_file():
        return configured
    return shutil.which("kubectl")


@unittest.skipUnless(_kubectl(), "kubectl is required to render DOKS Kustomize overlays")
class DoksObservabilityManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kubectl = _kubectl()

    def render(self, overlay: str) -> list[str]:
        result = subprocess.run(
            [
                self.kubectl,
                "kustomize",
                "--load-restrictor=LoadRestrictionsNone",
                str(ROOT / "kustomize" / "experiment-v2-doks" / overlay),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return [doc for doc in result.stdout.split("---") if doc.strip()]

    @staticmethod
    def resource(resources: list[str], kind: str, name: str) -> str:
        for document in resources:
            if re.search(rf"^kind: {re.escape(kind)}$", document, re.MULTILINE) and re.search(
                rf"^  name: {re.escape(name)}$", document, re.MULTILINE
            ):
                return document
        raise AssertionError(f"rendered resource {kind}/{name} not found")

    def assert_node_role(self, resources: list[str], kind: str, name: str, role: str) -> None:
        document = self.resource(resources, kind, name)
        self.assertRegex(
            document,
            rf"(?m)^      nodeSelector:\n        tcc\.experiment/role: {re.escape(role)}$",
        )

    def test_promtail_a_runs_only_on_nodes_that_host_the_sut(self):
        resources = self.render("observability-a")
        self.assert_node_role(resources, "DaemonSet", "promtail-a", "application")

    def test_doks_a_and_b_backends_keep_component_pools_separated(self):
        observability_a = self.render("observability-a")
        self.assert_node_role(observability_a, "Deployment", "jaeger-a", "jaeger-a")
        self.assert_node_role(observability_a, "Deployment", "loki-a", "observability-a")
        self.assert_node_role(observability_a, "Deployment", "prometheus-a", "observability-a")

        observability_b = self.render("observability-b")
        self.assert_node_role(observability_b, "Deployment", "jaeger-b", "jaeger-b")
        self.assert_node_role(observability_b, "Deployment", "loki-b", "observability-b")
        self.assert_node_role(observability_b, "Deployment", "prometheus-b", "observability-b")
        self.assert_node_role(observability_b, "Deployment", "otel-collector-b", "observability-b")
        self.assertFalse(any(re.search(r"^kind: DaemonSet$", doc, re.MULTILINE) for doc in observability_b))


if __name__ == "__main__":
    unittest.main()
