import json
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from scripts.experiment.doks_runtime import (
    DoksOptions,
    DoksRuntime,
    DoksRuntimeError,
    NODE_ROLES,
)


def ready_nodes():
    roles = ["application", "application", "jaeger-a", "jaeger-b",
             "observability-a", "observability-b"]
    return {"items": [
        {"metadata": {"name": f"worker-{index}", "labels": {
            "tcc.experiment/role": role,
        }}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        for index, role in enumerate(roles)
    ]}


class DoksOptionsTests(unittest.TestCase):
    def test_accepts_six_node_cpu_optimized_plan(self):
        DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 6, "c-4").validate()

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
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.module = self.root / "module"
        self.module.mkdir()
        self.state_root = self.root / "states"
        self.kubeconfig = self.root / "kubeconfig"
        self.options = DoksOptions("nyc1", "1.35.1-do.0", "tcc-registry", 6, "c-4")
        self.runtime = DoksRuntime(
            self.options, terraform="terraform-test", doctl="doctl-test",
            kubectl="kubectl-test",
            environment={"PATH": "/bin", "DIGITALOCEAN_TOKEN": "test-token",
                         "KUBECONFIG": str(self.kubeconfig)},
            module=self.module, state_root=self.state_root,
            ready_timeout_seconds=1, poll_interval_seconds=0,
        )

    def tearDown(self):
        self.temp.cleanup()

    @patch("scripts.experiment.doks_runtime.secrets.token_hex", return_value="a1b2c3d4")
    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_terraform_creates_pinned_six_node_topology_and_private_kubeconfig(
        self, run, _token
    ):
        self.runtime.state_root.mkdir()

        def fake_run(argv, **kwargs):
            if argv[:2] == ["terraform-test", "version"]:
                return CompletedProcess(argv, 0, '{"terraform_version":"1.17.2"}', "")
            if argv[:3] == ["doctl-test", "account", "get"]:
                return CompletedProcess(argv, 0, '{"account":{}}', "")
            if argv[:3] == ["doctl-test", "registries", "get"]:
                return CompletedProcess(argv, 0, '{"name":"tcc-registry"}', "")
            if argv[0] == "terraform-test":
                subcommand = argv[2]
                if subcommand == "apply":
                    self.runtime.state_file.write_text("private test state", encoding="utf-8")
                if subcommand == "output":
                    return CompletedProcess(argv, 0, "apiVersion: v1\ncontexts:\n- name: do-test\n", "")
                return CompletedProcess(argv, 0, "", "")
            if argv[0] == "kubectl-test" and "get-contexts" in argv:
                return CompletedProcess(argv, 0, "do-test\n", "")
            if argv[0] == "kubectl-test" and "get" in argv and "nodes" in argv:
                return CompletedProcess(argv, 0, json.dumps(ready_nodes()), "")
            self.fail(f"unexpected command: {argv}")

        run.side_effect = fake_run
        metadata = self.runtime.provision()

        self.assertEqual(metadata["iac"], "terraform")
        self.assertEqual(metadata["node_count"], "6")
        self.assertEqual(metadata["node_size"], "c-4")
        self.assertEqual(metadata["context"], "do-test")
        self.assertEqual(len(metadata["node_roles"]), 6)
        self.assertEqual({role: list(metadata["node_roles"].values()).count(role)
                          for role in NODE_ROLES}, NODE_ROLES)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any("-lockfile=readonly" in command for command in commands))
        plan = next(command for command in commands if "plan" in command)
        self.assertIn("-var=node_size=c-4", plan)
        self.assertTrue(any("apply" in command for command in commands))
        self.assertFalse(any(
            command[:4] == ["doctl-test", "kubernetes", "cluster", "create"]
            for command in commands
        ))
        self.assertTrue(self.kubeconfig.exists())
        self.assertEqual(self.kubeconfig.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.runtime.state_dir.stat().st_mode & 0o777, 0o700)

    def test_token_is_required_before_any_provider_operation(self):
        self.runtime.environment.pop("DIGITALOCEAN_TOKEN")
        self.runtime.environment.pop("DO_API_TOKEN", None)
        with self.assertRaisesRegex(DoksRuntimeError, "API token is required"):
            self.runtime.preflight()

    def test_do_api_token_alias_is_mapped_to_provider_variable(self):
        runtime = DoksRuntime(
            self.options,
            terraform="terraform-test",
            environment={"PATH": "/bin", "DO_API_TOKEN": "alias-secret"},
            module=self.module,
            state_root=self.state_root,
        )

        terraform_environment = runtime._terraform_env()

        self.assertEqual(terraform_environment["DIGITALOCEAN_TOKEN"], "alias-secret")
        self.assertEqual(terraform_environment["DIGITALOCEAN_ACCESS_TOKEN"], "alias-secret")
        self.assertEqual(terraform_environment["DO_API_TOKEN"], "alias-secret")
        self.assertNotIn("alias-secret", runtime._redact("alias-secret"))

    @patch("scripts.experiment.doks_runtime.secrets.token_hex", return_value="a1b2c3d4")
    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_plan_only_authenticates_plans_and_removes_temporary_state(self, run, _token):
        runtime = DoksRuntime(
            DoksOptions("nyc1", "1.35.10-do.0"),
            terraform="terraform-test",
            doctl="doctl-test",
            environment={"PATH": "/bin", "DO_API_TOKEN": "test-token"},
            module=self.module,
            state_root=self.state_root,
        )

        def fake_run(argv, **kwargs):
            if argv[:2] == ["terraform-test", "version"]:
                return CompletedProcess(argv, 0, '{"terraform_version":"1.17.2"}', "")
            if argv[:3] == ["doctl-test", "account", "get"]:
                self.assertEqual(kwargs["env"]["DIGITALOCEAN_ACCESS_TOKEN"], "test-token")
                return CompletedProcess(argv, 0, '{"account":{}}', "")
            if argv[0] == "terraform-test":
                if "plan" in argv:
                    return CompletedProcess(
                        argv, 0, "Plan: 5 to add, 0 to change, 0 to destroy.\n", ""
                    )
                return CompletedProcess(argv, 0, "", "")
            self.fail(f"unexpected command: {argv}")

        run.side_effect = fake_run
        output = runtime.plan_only()

        self.assertIn("5 to add", output)
        self.assertFalse(runtime.state_dir.exists())
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any("plan" in command for command in commands))
        self.assertFalse(any("apply" in command for command in commands))
        self.assertFalse(any("registries" in command for command in commands))

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_normal_preflight_requires_registry_but_plan_preflight_does_not(self, run):
        runtime = DoksRuntime(
            DoksOptions("nyc1", "1.35.10-do.0"),
            terraform="terraform-test",
            doctl="doctl-test",
            environment={"PATH": "/bin", "DO_API_TOKEN": "test-token"},
            module=self.module,
            state_root=self.state_root,
        )
        run.side_effect = [
            CompletedProcess([], 0, '{"terraform_version":"1.17.2"}', ""),
            CompletedProcess([], 0, '{"account":{}}', ""),
        ]
        with self.assertRaisesRegex(DoksRuntimeError, "Container Registry"):
            runtime.preflight()
        self.assertEqual(run.call_count, 2)

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_cleanup_destroys_only_private_terraform_state(self, run):
        self.runtime.state_dir.mkdir(parents=True)
        self.runtime.state_file.write_text("private state", encoding="utf-8")

        def fake_run(argv, **kwargs):
            if argv[0] == "terraform-test":
                if "state" in argv and "list" in argv:
                    return CompletedProcess(argv, 0, "", "")
                return CompletedProcess(argv, 0, "destroy complete", "")
            self.fail(f"unexpected command: {argv}")

        run.side_effect = fake_run
        self.runtime.cleanup()

        commands = [call.args[0] for call in run.call_args_list]
        destroy_index = next(i for i, command in enumerate(commands) if "destroy" in command)
        self.assertEqual(sum("destroy" in command for command in commands), 1)
        self.assertFalse(any(command[0] == "kubectl-test" for command in commands))
        self.assertLess(destroy_index, next(
            i for i, command in enumerate(commands) if command[2:4] == ["state", "list"]
        ))
        self.assertFalse(self.runtime.state_dir.exists())

    @patch("scripts.experiment.doks_runtime.subprocess.run")
    def test_failed_destroy_preserves_private_state_for_recovery(self, run):
        self.runtime.state_dir.mkdir(parents=True)
        self.runtime.state_file.write_text("private state", encoding="utf-8")
        run.return_value = CompletedProcess([], 1, "", "provider error")
        with self.assertRaisesRegex(DoksRuntimeError, "provider error"):
            self.runtime.cleanup()
        self.assertTrue(self.runtime.state_file.exists())


if __name__ == "__main__":
    unittest.main()
