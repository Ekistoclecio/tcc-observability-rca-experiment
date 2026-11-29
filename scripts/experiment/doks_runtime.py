"""Provision and clean up one owned DigitalOcean Kubernetes experiment cluster."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import secrets
import subprocess
from typing import Any, Mapping


class DoksRuntimeError(RuntimeError):
    """A fail-closed DOKS lifecycle or preflight error."""


@dataclass(frozen=True)
class DoksOptions:
    region: str
    kubernetes_version: str
    registry_name: str
    node_count: int = 6
    node_size: str = "c-4"

    def validate(self) -> None:
        for name, value, pattern in (
            ("region", self.region, r"[a-z0-9-]+"),
            ("Kubernetes version", self.kubernetes_version, r"[0-9]+\.[0-9]+\.[0-9]+-do\.[0-9]+"),
            ("registry name", self.registry_name, r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]"),
            ("node size", self.node_size, r"[a-z0-9-]+"),
        ):
            if not re.fullmatch(pattern, value):
                raise DoksRuntimeError(f"invalid DOKS {name}: {value!r}")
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
    """Owns a unique DOKS cluster and never deletes a cluster it did not create."""

    def __init__(
        self,
        options: DoksOptions,
        *,
        doctl: str = "doctl",
        kubectl: str = "kubectl",
        environment: Mapping[str, str] | None = None,
    ) -> None:
        options.validate()
        self.options = options
        self.doctl = doctl
        self.kubectl = kubectl
        self.environment = dict(os.environ if environment is None else environment)
        suffix = secrets.token_hex(4)
        self.cluster_name = f"tcc-experiment-v2-{suffix}"
        self.context = f"tcc-experiment-v2-{suffix}"
        self.create_attempted = False
        self.created = False

    def _run(self, argv: list[str], *, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                argv, text=True, capture_output=True, check=False,
                timeout=timeout, env=self.environment,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DoksRuntimeError(
                f"DOKS command failed to run ({type(exc).__name__}): {argv[0]}"
            ) from None
        if check and result.returncode:
            detail = (result.stderr or result.stdout).strip()
            token = self.environment.get("DIGITALOCEAN_ACCESS_TOKEN")
            if token:
                detail = detail.replace(token, "[REDACTED]")
            raise DoksRuntimeError(
                f"DOKS command failed ({result.returncode}): {' '.join(argv)}\n{detail}"
            )
        return result

    def preflight(self) -> None:
        self._run([self.doctl, "account", "get", "--output", "json"])
        registry = self._run(
            [self.doctl, "registries", "get", self.options.registry_name, "--output", "json"]
        )
        try:
            data = json.loads(registry.stdout)
        except json.JSONDecodeError:
            raise DoksRuntimeError("doctl returned invalid registry JSON") from None
        if not data:
            raise DoksRuntimeError(f"DigitalOcean registry not found: {self.options.registry_name}")
        clusters = self._run(
            [self.doctl, "kubernetes", "cluster", "list", "--output", "json"]
        )
        try:
            items = json.loads(clusters.stdout)
        except json.JSONDecodeError:
            raise DoksRuntimeError("doctl returned invalid cluster-list JSON") from None
        if any(item.get("name") == self.cluster_name for item in items):
            raise DoksRuntimeError("generated DOKS cluster name unexpectedly already exists")

    def provision(self) -> dict[str, Any]:
        self.preflight()
        pool = (
            f"name=experiment-workers;size={self.options.node_size};"
            f"count={self.options.node_count};label=tcc-experiment-v2=true"
        )
        self.create_attempted = True
        self._run(
            [
                self.doctl, "kubernetes", "cluster", "create", self.cluster_name,
                "--region", self.options.region,
                "--version", self.options.kubernetes_version,
                "--node-pool", pool,
                "--auto-upgrade=false",
                "--ha=false",
                "--set-current-context=false",
                "--update-kubeconfig=false",
                "--wait",
                "--wait-timeout", "45m",
                "--tag", "tcc-experiment-v2",
            ],
            timeout=2800,
        )
        self.created = True
        self._run(
            [
                self.doctl, "kubernetes", "cluster", "kubeconfig", "save",
                self.cluster_name, "--alias", self.context, "--set-current-context=false",
            ],
        )
        cluster_info = self._run(
            [self.kubectl, "--context", self.context, "get", "nodes", "-o", "json"]
        )
        try:
            nodes = json.loads(cluster_info.stdout).get("items", [])
        except json.JSONDecodeError:
            raise DoksRuntimeError("kubectl returned invalid node-list JSON") from None
        if len(nodes) != self.options.node_count:
            raise DoksRuntimeError(
                f"DOKS node count mismatch: expected {self.options.node_count}, found {len(nodes)}"
            )
        for node in nodes:
            conditions = node.get("status", {}).get("conditions", [])
            if not any(item.get("type") == "Ready" and item.get("status") == "True"
                       for item in conditions):
                raise DoksRuntimeError(
                    f"DOKS node is not Ready: {node.get('metadata', {}).get('name', '<unknown>')}"
                )
        node_names = sorted(
            item.get("metadata", {}).get("name", "") for item in nodes
        )
        if any(not name for name in node_names):
            raise DoksRuntimeError("DOKS returned a worker node without a name")
        roles = (
            "jaeger-a", "jaeger-b", "observability-a", "observability-b",
            "application", "application",
        )
        if len(node_names) != len(roles):
            raise DoksRuntimeError(
                "the six-node DOKS placement plan requires exactly six worker nodes"
            )
        node_roles: dict[str, str] = {}
        for node_name, role in zip(node_names, roles, strict=True):
            self._run([
                self.kubectl, "--context", self.context, "label", "node", node_name,
                f"tcc.experiment/role={role}", "--overwrite",
            ])
            node_roles[node_name] = role
        return {
            "cluster_name": self.cluster_name,
            "context": self.context,
            "region": self.options.region,
            "kubernetes_version": self.options.kubernetes_version,
            "node_size": self.options.node_size,
            "node_count": str(self.options.node_count),
            "registry_name": self.options.registry_name,
            "node_roles": node_roles,
        }

    def cleanup(self) -> None:
        if not self.create_attempted:
            return
        listed = self._run(
            [self.doctl, "kubernetes", "cluster", "list", "--output", "json"],
            check=False,
        )
        if listed.returncode:
            raise DoksRuntimeError(
                "cannot verify ownership of the generated DOKS cluster; refusing deletion"
            )
        try:
            items: list[dict[str, Any]] = json.loads(listed.stdout)
        except json.JSONDecodeError:
            raise DoksRuntimeError(
                "cannot parse DOKS cluster inventory; refusing deletion"
            ) from None
        owned = next((item for item in items if item.get("name") == self.cluster_name), None)
        if owned is None:
            return
        tags = set(owned.get("tags") or [])
        if "tcc-experiment-v2" not in tags:
            raise DoksRuntimeError(
                "generated cluster lacks experiment ownership tag; refusing deletion"
            )
        self._run(
            [self.doctl, "kubernetes", "cluster", "delete", self.cluster_name,
             "--force", "--dangerous", "--update-kubeconfig=false"],
            timeout=1800,
        )
