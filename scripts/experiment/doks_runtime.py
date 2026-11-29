"""Provision and destroy the run-owned DOKS infrastructure with Terraform."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from typing import Any, Mapping

from scripts.experiment.configuration import ROOT


TERRAFORM_MODULE = ROOT / "terraform/experiment-v2-doks"
STATE_ROOT = ROOT / "artifacts/experiment/doks-terraform"
PINNED_TERRAFORM_VERSION = "1.17.2"
NODE_ROLES = {
    "application": 2,
    "jaeger-a": 1,
    "jaeger-b": 1,
    "observability-a": 1,
    "observability-b": 1,
}


class DoksRuntimeError(RuntimeError):
    """A fail-closed DOKS/Terraform lifecycle or preflight error."""


@dataclass(frozen=True)
class DoksOptions:
    region: str
    kubernetes_version: str
    registry_name: str | None = None
    node_count: int = 6
    node_size: str = "c-4"

    def validate(self) -> None:
        for name, value, pattern in (
            ("region", self.region, r"[a-z0-9-]+"),
            ("Kubernetes version", self.kubernetes_version,
             r"[0-9]+\.[0-9]+\.[0-9]+-do\.[0-9]+"),
            ("node size", self.node_size, r"[a-z0-9-]+"),
        ):
            if not re.fullmatch(pattern, value):
                raise DoksRuntimeError(f"invalid DOKS {name}: {value!r}")
        if self.registry_name is not None and not re.fullmatch(
            r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", self.registry_name
        ):
            raise DoksRuntimeError(f"invalid DOKS registry name: {self.registry_name!r}")
        if self.node_size != "c-4":
            raise DoksRuntimeError(
                "the validated DOKS resource plan currently supports only c-4 "
                "(CPU-Optimized 4 vCPU/8 GiB) workers"
            )
        if self.node_count != 6:
            raise DoksRuntimeError(
                "the validated DOKS placement plan currently requires exactly 6 worker nodes"
            )


class DoksRuntime:
    """Owns one private Terraform state and destroys only resources in that state."""

    def __init__(
        self,
        options: DoksOptions,
        *,
        terraform: str = "terraform",
        doctl: str = "doctl",
        kubectl: str = "kubectl",
        environment: Mapping[str, str] | None = None,
        module: Path = TERRAFORM_MODULE,
        state_root: Path = STATE_ROOT,
        ready_timeout_seconds: int = 1200,
        poll_interval_seconds: float = 5.0,
        cluster_name: str | None = None,
    ) -> None:
        options.validate()
        self.options = options
        self.terraform = terraform
        self.doctl = doctl
        self.kubectl = kubectl
        self.environment = dict(os.environ if environment is None else environment)
        token = next((self.environment.get(key, "").strip() for key in (
            "DIGITALOCEAN_TOKEN", "DO_API_TOKEN", "DIGITALOCEAN_ACCESS_TOKEN"
        ) if self.environment.get(key, "").strip()), "")
        if token:
            self.environment.setdefault("DIGITALOCEAN_TOKEN", token)
            self.environment.setdefault("DIGITALOCEAN_ACCESS_TOKEN", token)
        self.module = module
        self.state_root = state_root
        self.ready_timeout_seconds = ready_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        suffix = secrets.token_hex(4)
        self.cluster_name = cluster_name or f"tcc-experiment-v2-{suffix}"
        if not re.fullmatch(r"tcc-experiment-v2-[a-f0-9]{8}", self.cluster_name):
            raise DoksRuntimeError("invalid run-owned DOKS cluster name")
        self.context = ""
        self.state_dir = self.state_root / self.cluster_name
        self.state_file = self.state_dir / "terraform.tfstate"
        self.tf_data_dir = self.state_dir / "terraform-data"
        self.plan_file = self.state_dir / "run.tfplan"
        self.apply_attempted = False
        self.created = False

    def attach_existing(self) -> dict[str, Any]:
        """Reattach only to a run-owned cluster with its private Terraform state."""
        if self.state_dir.is_symlink() or not self.state_file.is_file():
            raise DoksRuntimeError(
                f"retained run has no safe Terraform state for {self.cluster_name}"
            )
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise DoksRuntimeError("retained run Terraform state is unreadable") from None
        names = [
            instance.get("attributes", {}).get("name")
            for resource in state.get("resources", [])
            if resource.get("type") == "digitalocean_kubernetes_cluster"
            for instance in resource.get("instances", [])
        ]
        if names != [self.cluster_name]:
            raise DoksRuntimeError("retained Terraform state does not identify the requested cluster")
        self.created = True
        self.apply_attempted = True
        self._read_kubeconfig()
        node_roles = self._wait_for_nodes()
        return {
            "backend": "doks", "iac": "terraform",
            "terraform_version": PINNED_TERRAFORM_VERSION,
            "digitalocean_provider_version": "2.109.0",
            "cluster_name": self.cluster_name, "context": self.context,
            "region": self.options.region,
            "kubernetes_version": self.options.kubernetes_version,
            "node_size": self.options.node_size,
            "node_count": str(self.options.node_count),
            "registry_name": self.options.registry_name,
            "node_roles": node_roles,
            "reattached_for_resume": True,
        }

    def _redact(self, value: str) -> str:
        for key in ("DIGITALOCEAN_TOKEN", "DIGITALOCEAN_ACCESS_TOKEN", "DO_API_TOKEN"):
            token = self.environment.get(key)
            if token:
                value = value.replace(token, "[REDACTED]")
        return value

    def _run(
        self,
        argv: list[str],
        *,
        check: bool = True,
        timeout: int = 60,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                argv, text=True, capture_output=True, check=False,
                timeout=timeout, env=dict(env or self.environment),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DoksRuntimeError(
                f"command failed to run ({type(exc).__name__}): {Path(argv[0]).name}"
            ) from None
        if check and result.returncode:
            detail = self._redact((result.stderr or result.stdout).strip())
            command = " ".join(self._redact(item) for item in argv)
            raise DoksRuntimeError(
                f"command failed ({result.returncode}): {command}\n{detail}"
            )
        return result

    def _terraform_env(self) -> dict[str, str]:
        env = self.environment.copy()
        env["TF_DATA_DIR"] = str(self.tf_data_dir)
        env["TF_IN_AUTOMATION"] = "1"
        return env

    def _tf(self, *args: str, timeout: int = 3600) -> subprocess.CompletedProcess[str]:
        return self._run(
            [self.terraform, f"-chdir={self.module}", *args],
            timeout=timeout,
            env=self._terraform_env(),
        )

    def preflight(self, *, require_registry: bool = True) -> None:
        token = self.environment.get("DIGITALOCEAN_TOKEN", "").strip()
        if not token:
            raise DoksRuntimeError(
                "DigitalOcean API token is required: set DIGITALOCEAN_TOKEN in the shell or "
                "DO_API_TOKEN in the ignored local .env file"
            )
        if not self.module.is_dir():
            raise DoksRuntimeError(f"Terraform DOKS module is missing: {self.module}")
        try:
            actual = json.loads(self._run([self.terraform, "version", "-json"]).stdout)[
                "terraform_version"
            ]
        except (json.JSONDecodeError, KeyError, TypeError):
            raise DoksRuntimeError("Terraform returned an unreadable version response") from None
        if actual != PINNED_TERRAFORM_VERSION:
            raise DoksRuntimeError(
                f"Terraform: found {actual!r}; expected pinned {PINNED_TERRAFORM_VERSION}."
            )
        self._run([self.doctl, "account", "get", "--output", "json"])
        if self.options.registry_name:
            registry = self._run(
                [self.doctl, "registries", "get", self.options.registry_name, "--output", "json"]
            )
            try:
                data = json.loads(registry.stdout)
            except json.JSONDecodeError:
                raise DoksRuntimeError("doctl returned invalid registry JSON") from None
            if not data:
                raise DoksRuntimeError(
                    f"DigitalOcean registry not found: {self.options.registry_name}"
                )
        elif require_registry:
            raise DoksRuntimeError("an existing DigitalOcean Container Registry is required")
        if self.state_dir.exists():
            raise DoksRuntimeError(
                f"private Terraform state path already exists; refusing to reuse it: {self.state_dir}"
            )
        stale_states = sorted(
            path for path in self.state_root.glob("tcc-experiment-v2-*")
            if path.is_dir() and path != self.state_dir
        ) if self.state_root.exists() else []
        if stale_states:
            raise DoksRuntimeError(
                "previous Terraform state directories remain; refusing to provision another "
                "cluster until they are inspected and cleaned: "
                + ", ".join(str(path) for path in stale_states)
            )

    def _terraform_init_and_validate(self) -> None:
        self.state_dir.mkdir(parents=True, mode=0o700)
        os.chmod(self.state_dir, 0o700)
        self.tf_data_dir.mkdir(mode=0o700)
        self._tf(
            "init", "-input=false", "-no-color", "-lockfile=readonly",
            f"-backend-config=path={self.state_file}", timeout=1200,
        )
        self._tf("validate", "-no-color", timeout=300)

    def _variables(self) -> list[str]:
        return [
            f"-var=cluster_name={self.cluster_name}",
            f"-var=region={self.options.region}",
            f"-var=kubernetes_version={self.options.kubernetes_version}",
            f"-var=node_size={self.options.node_size}",
        ]

    def _read_kubeconfig(self) -> None:
        output = self._tf("output", "-raw", "kubeconfig", timeout=60)
        kubeconfig = self.environment.get("KUBECONFIG")
        if not kubeconfig:
            raise DoksRuntimeError("private KUBECONFIG path was not configured by the runner")
        path = Path(kubeconfig)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        path.write_text(output.stdout, encoding="utf-8")
        os.chmod(path, 0o600)
        contexts = self._run([
            self.kubectl, "--kubeconfig", str(path), "config", "get-contexts", "-o", "name"
        ])
        found = [line.strip() for line in contexts.stdout.splitlines() if line.strip()]
        if len(found) != 1:
            raise DoksRuntimeError(
                f"Terraform kubeconfig must contain exactly one context; found {len(found)}"
            )
        self.context = found[0]

    def _wait_for_nodes(self) -> dict[str, str]:
        deadline = time.monotonic() + self.ready_timeout_seconds
        last_problem = "node list not available"
        while time.monotonic() < deadline:
            result = self._run([
                self.kubectl, "--kubeconfig", self.environment["KUBECONFIG"],
                "--context", self.context, "get", "nodes", "-o", "json",
            ], check=False)
            if result.returncode == 0:
                try:
                    nodes = json.loads(result.stdout).get("items", [])
                except json.JSONDecodeError:
                    nodes = []
                if len(nodes) == self.options.node_count:
                    roles: dict[str, str] = {}
                    not_ready = []
                    for node in nodes:
                        metadata = node.get("metadata", {})
                        name = metadata.get("name", "")
                        role = (metadata.get("labels") or {}).get("tcc.experiment/role")
                        conditions = node.get("status", {}).get("conditions", [])
                        ready = any(
                            condition.get("type") == "Ready"
                            and condition.get("status") == "True"
                            for condition in conditions
                        )
                        if not name or role not in NODE_ROLES:
                            last_problem = f"node has missing name or unsupported role: {name!r}/{role!r}"
                            break
                        roles[name] = role
                        if not ready:
                            not_ready.append(name)
                    else:
                        role_counts = {role: list(roles.values()).count(role) for role in NODE_ROLES}
                        if role_counts == NODE_ROLES and not not_ready:
                            return roles
                        last_problem = (
                            f"roles={role_counts}; non_ready={not_ready}"
                        )
                else:
                    last_problem = (
                        f"expected {self.options.node_count} nodes, found {len(nodes)}"
                    )
            else:
                last_problem = self._redact(result.stderr.strip()) or "kubectl get nodes failed"
            time.sleep(self.poll_interval_seconds)
        raise DoksRuntimeError(f"DOKS nodes did not become Ready before timeout: {last_problem}")

    def provision(self) -> dict[str, Any]:
        self.preflight()
        self._terraform_init_and_validate()
        print("[DOKS/Terraform] Planejando cluster e 5 pools fixos...", flush=True)
        self._tf(
            "plan", "-input=false", "-no-color", f"-out={self.plan_file}",
            *self._variables(), timeout=1800,
        )
        self.apply_attempted = True
        print("[DOKS/Terraform] Aplicando plano; recursos podem levar alguns minutos...", flush=True)
        self._tf("apply", "-input=false", "-no-color", str(self.plan_file), timeout=3600)
        self.created = True
        self._read_kubeconfig()
        node_roles = self._wait_for_nodes()
        return {
            "backend": "doks",
            "iac": "terraform",
            "terraform_version": PINNED_TERRAFORM_VERSION,
            "digitalocean_provider_version": "2.109.0",
            "cluster_name": self.cluster_name,
            "context": self.context,
            "region": self.options.region,
            "kubernetes_version": self.options.kubernetes_version,
            "node_size": self.options.node_size,
            "node_count": str(self.options.node_count),
            "registry_name": self.options.registry_name,
            "node_roles": node_roles,
        }

    def plan_only(self) -> str:
        """Validate cloud access and show the Terraform plan without applying it."""
        self.preflight(require_registry=bool(self.options.registry_name))
        try:
            self._terraform_init_and_validate()
            print("[DOKS/Terraform] Gerando plano; nenhum recurso será criado...", flush=True)
            result = self._tf(
                "plan", "-input=false", "-no-color", f"-out={self.plan_file}",
                *self._variables(), timeout=1800,
            )
            output = self._redact(result.stdout)
            if output:
                print(output, end="" if output.endswith("\n") else "\n", flush=True)
            return output
        finally:
            # Plan-only owns no remote resources. Do not leave a private plan that
            # could be mistaken for an applied run or block the next preflight.
            shutil.rmtree(self.state_dir, ignore_errors=True)

    def cleanup(self) -> None:
        if not self.state_dir.exists():
            return
        state_exists = self.state_file.is_file()
        if self.apply_attempted and not state_exists:
            raise DoksRuntimeError(
                "Terraform apply was attempted but produced no local state; retaining the "
                f"private directory for recovery: {self.state_dir}"
            )
        if state_exists:
            print("[DOKS/Terraform] Destruindo somente recursos registrados no state privado...",
                  flush=True)
            self._tf(
                "destroy", "-auto-approve", "-input=false", "-no-color",
                *self._variables(), timeout=3600,
            )
            listed = self._tf("state", "list", timeout=120)
            if listed.stdout.strip():
                raise DoksRuntimeError(
                    "Terraform destroy returned success but the private state still contains resources"
                )
        shutil.rmtree(self.state_dir)
