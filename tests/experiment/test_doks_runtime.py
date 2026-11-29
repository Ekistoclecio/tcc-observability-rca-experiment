import json
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from scripts.experiment.doks_runtime import DoksOptions, DoksRuntime, DoksRuntimeError


def ready_nodes(count=6):
    return {"items": [
        {"metadata": {"name": f"worker-{index}"}, "status": {"conditions": [
            {"type": "Ready", "status": "True"}
        ]}}
        for index in range(count)
    ]}


class DoksOptionsTests(unittest.TestCase):
    def test_accepts_six_node_cpu_optimized_plan(self):
        options = DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 6, "c-4")
        options.validate()

    def test_rejects_invalid_option_values(self):
        invalid = [
            DoksOptions("NYC1", "1.35.1-do.0", "tcc-registry"),
            DoksOptions("nyc1", "latest", "tcc-registry"),
            DoksOptions("nyc1", "1.35.1-do.0", "bad_registry"),
            DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 11),
            DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 5),
            DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 6, "s-4vcpu-8gb"),
        ]
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(DoksRuntimeError):
                options.validate()


class DoksRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.options = DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 6, "c-4")
        self.runtime = DoksRuntime(
            self.options, doctl="doctl-test", kubectl="kubectl-test",
            environment={"PATH": "/bin"},
        )

    @patch("scripts.experiment.doks_runtime.secrets.token_hex", return_value="a1b2c3d4")
    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_provisions_pinned_cluster_without_switching_user_context(
        self, run, _token
    ):
        run.side_effect = [
            CompletedProcess([], 0, '{"account":{}}', ""),
            CompletedProcess([], 0, '{"name":"tcc-registry"}', ""),
            CompletedProcess([], 0, "[]", ""),
            CompletedProcess([], 0, "cluster created", ""),
            CompletedProcess([], 0, "kubeconfig saved", ""),
            CompletedProcess([], 0, json.dumps(ready_nodes()), ""),
            *(CompletedProcess([], 0, "labeled", "") for _ in range(6)),
        ]

        metadata = self.runtime.provision()

        self.assertEqual(metadata["node_count"], "6")
        self.assertEqual(metadata["node_size"], "c-4")
        self.assertEqual(sorted(metadata["node_roles"].values()), sorted([
            "jaeger-a", "jaeger-b", "observability-a", "observability-b",
            "application", "application",
        ]))
        create = run.call_args_list[3].args[0]
        self.assertIn("1.35.1-do.0", create)
        self.assertIn("count=6", create[create.index("--node-pool") + 1])
        self.assertIn("size=c-4", create[create.index("--node-pool") + 1])
        self.assertIn("--set-current-context=false", create)
        self.assertIn("--update-kubeconfig=false", create)
        save = run.call_args_list[4].args[0]
        self.assertIn("--set-current-context=false", save)
        self.assertEqual(run.call_count, 12)

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_node_count_mismatch_fails_closed(self, run):
        run.side_effect = [
            CompletedProcess([], 0, "{}", ""),
            CompletedProcess([], 0, '{"name":"tcc-registry"}', ""),
            CompletedProcess([], 0, "[]", ""),
            CompletedProcess([], 0, "cluster created", ""),
            CompletedProcess([], 0, "kubeconfig saved", ""),
            CompletedProcess([], 0, json.dumps(ready_nodes(5)), ""),
        ]
        with self.assertRaisesRegex(DoksRuntimeError, "node count mismatch"):
            self.runtime.provision()

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_cleanup_refuses_to_delete_cluster_without_ownership_tag(self, run):
        self.runtime.create_attempted = True
        run.return_value = CompletedProcess([], 0, json.dumps([{
            "name": self.runtime.cluster_name, "tags": ["unrelated"]
        }]), "")
        with self.assertRaisesRegex(DoksRuntimeError, "refusing deletion"):
            self.runtime.cleanup()
        self.assertEqual(run.call_count, 1)

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_cleanup_deletes_only_generated_tagged_cluster(self, run):
        self.runtime.create_attempted = True
        run.side_effect = [
            CompletedProcess([], 0, json.dumps([
                {"name": "another-cluster", "tags": ["tcc-experiment-v2"]},
                {"name": self.runtime.cluster_name, "tags": ["tcc-experiment-v2"]},
            ]), ""),
            CompletedProcess([], 0, "deleted", ""),
        ]

        self.runtime.cleanup()

        delete = run.call_args_list[1].args[0]
        self.assertIn(self.runtime.cluster_name, delete)
        self.assertIn("--dangerous", delete)
        self.assertNotIn("another-cluster", delete)

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_cleanup_refuses_delete_when_cluster_inventory_unavailable(self, run):
        self.runtime.create_attempted = True
        run.return_value = CompletedProcess([], 1, "", "API unavailable")
        with self.assertRaisesRegex(DoksRuntimeError, "refusing deletion"):
            self.runtime.cleanup()
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
