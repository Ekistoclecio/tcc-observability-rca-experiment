#!/usr/bin/env python3
"""Run the frozen F1-F5 validation and publish artifacts only after all gates pass."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
import secrets
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import tempfile
import traceback
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping

from collect_raw import (
    CollectionError as RawCollectionError,
    query_url,
    readiness,
    request_bytes,
    reserve_local_port,
    trace_chunk_paths,
    wait_for_forward,
    verify_bundle,
)
from scripts.experiment.fault_smoke import verify_checkout_network_effect_absent
from scripts.experiment.result_layout import (
    FAULT_ORDER_ALGORITHM, ResultLayoutError, create_run_tree, next_run_id,
    outer_hashes, shuffled_instance_ids,
    publish_atomic, verify_run, write_json as _write_json,
)
from scripts.experiment.configuration import (
    DEFAULT_FAULT_ACTIVE_SECONDS, MIN_FAULT_ACTIVE_SECONDS,
)
from scripts.experiment.recovery import (
    RunCheckpoint, load_checkpoint, resumable_stage, save_checkpoint, validate_resume,
)


ROOT = Path(__file__).resolve().parents[2]
EXPERIMENT = ROOT / "docs/experiment"
VERSIONS = ROOT / "config/experiment/environment/versions.env"
FAULT_CONFIG = ROOT / "config/experiment/faults.json"
WORKLOAD = ROOT / "scripts/experiment/workload.py"
FAULT_RUNNER = ROOT / "scripts/experiment/fault_smoke.py"
COLLECTOR = ROOT / "scripts/experiment/collect_raw.py"
BUILDER = ROOT / "scripts/experiment/build_dataset.py"
RCA_BUILDER = ROOT / "scripts/experiment/build_rca_input.py"
SEMANTIC_VALIDATOR = ROOT / "scripts/experiment/validate_raw_semantics.py"
PROVENANCE_VALIDATOR = ROOT / "scripts/experiment/deployment/verify_provenance.py"

FAULTS = {
    "F1": ("cpu_saturation", "checkoutservice", "service"),
    "F2": ("network_latency", "checkoutservice -> paymentservice", "service_edge"),
    "F3": ("service_unavailable", "paymentservice", "service"),
    "F4": ("application_exception", "paymentservice/Charge", "operation"),
    "F5": ("datastore_unavailable", "redis-cart", "datastore"),
}
# Kubelet cAdvisor statistics can refresh more slowly than Prometheus scrapes.
# Sixty seconds gives the CPU counter multiple collection cycles during a fault.


class IntegratedRunError(RuntimeError):
    pass


LAST_WORK_DIR: Path | None = None
FINALIZATION_EVENTS: list[dict[str, Any]] | None = None
LAST_FINALIZATION_FAILURE: dict[str, Any] | None = None
PUBLISHED_FINAL_PATHS: list[Path] = []
FINALIZATION_SCRATCH: Path | None = None
FINALIZATION_TEMP_PATHS: list[Path] = []


def filesystem_snapshot(path: Path | str) -> dict[str, Any]:
    raw = os.fspath(path)
    candidate = Path(path)
    try:
        cwd = os.getcwd()
    except OSError as exc:
        cwd = f"<unavailable: {exc!r}>"
    absolute = candidate if candidate.is_absolute() else Path(cwd) / candidate
    try:
        resolved_absolute = str(absolute.resolve(strict=False))
    except OSError as exc:
        resolved_absolute = f"<unavailable: {exc!r}>"
    result: dict[str, Any] = {
        "raw_path": raw,
        "absolute_path": resolved_absolute,
        "cwd": cwd,
    }
    for key, check in (("exists", candidate.exists), ("is_file", candidate.is_file),
                       ("is_dir", candidate.is_dir), ("is_symlink", candidate.is_symlink)):
        try:
            result[key] = check()
        except OSError as exc:
            result[key] = {"error": repr(exc), "errno": exc.errno}
    for key, target in (("stat", candidate), ("parent_stat", candidate.parent)):
        try:
            stat_result = target.stat()
            result[key] = {
                "path": str(target.resolve(strict=False)),
                "mode": oct(stat_result.st_mode & 0o7777),
                "uid": stat_result.st_uid,
                "gid": stat_result.st_gid,
                "size": stat_result.st_size,
            }
        except OSError as exc:
            result[key] = {"path": str(target), "error": repr(exc), "errno": exc.errno}
    process = {}
    for key, getter in (("uid", getattr(os, "getuid", None)),
                        ("euid", getattr(os, "geteuid", None)),
                        ("gid", getattr(os, "getgid", None)),
                        ("egid", getattr(os, "getegid", None)),
                        ("groups", getattr(os, "getgroups", None))):
        if getter is None:
            process[key] = None if key != "groups" else []
            continue
        try:
            process[key] = getter()
        except OSError as exc:
            process[key] = {"error": repr(exc), "errno": exc.errno}
    result["process"] = process
    return result


def observe_filesystem(operation: str, path: Path, action):
    """Record hash-manifest filesystem operations without changing their behavior."""
    global FINALIZATION_EVENTS
    if (FINALIZATION_EVENTS is None or
            (path.name != "hashes.sha256" and not operation.startswith("publish"))):
        return action()
    started_ns = time.time_ns()
    event: dict[str, Any] = {
        "operation": operation,
        "timestamp_before_ns": started_ns,
        "before": filesystem_snapshot(path),
    }
    try:
        result = action()
    except BaseException as exc:
        event.update({
            "status": "FAIL",
            "timestamp_after_ns": time.time_ns(),
            "elapsed_ns": time.time_ns() - started_ns,
            "exception_type": type(exc).__name__,
            "exception_repr": repr(exc),
            "errno": getattr(exc, "errno", None),
            "filename": getattr(exc, "filename", None),
            "filename2": getattr(exc, "filename2", None),
            "traceback": traceback.format_exc(),
            "after": filesystem_snapshot(path),
        })
        FINALIZATION_EVENTS.append(event)
        raise
    event.update({
        "status": "PASS",
        "timestamp_after_ns": time.time_ns(),
        "elapsed_ns": time.time_ns() - started_ns,
        "after": filesystem_snapshot(path),
    })
    FINALIZATION_EVENTS.append(event)
    return result


class PreserveWorkOnError:
    """Keep intermediate evidence in a run-owned artifact directory on failure."""

    def __init__(self, recovery_path: Path, *, resume: bool = False) -> None:
        self.recovery_path = recovery_path
        self.resume = resume

    def __enter__(self) -> Path:
        global LAST_WORK_DIR
        self.path = (self.recovery_path if self.resume else
                     Path(tempfile.mkdtemp(prefix="tcc-experiment-v2-battery-")))
        LAST_WORK_DIR = self.path
        return self.path

    def _write_failure_record(self, exc_type, exc, exc_traceback) -> None:
        failures = self.path / "failures"
        failures.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {
            "recorded_at_epoch_ns": time.time_ns(),
            "exception_type": exc_type.__name__ if exc_type else "UnknownError",
            "message": redact_diagnostic_text(str(exc), os.environ) if exc else "",
            "traceback": redact_diagnostic_text(
                "".join(traceback.format_exception(exc_type, exc, exc_traceback)),
                os.environ,
            ) if exc_type else "",
        }
        path = failures / f"failure-{record['recorded_at_epoch_ns']}.json"
        _write_json(path, record)
        os.chmod(path, 0o600)

    def _archive_recovery_diagnostics(self) -> None:
        """Keep failed collection attempts and failure records after a successful resume."""
        if not self.resume:
            return
        candidates = []
        for path in self.path.rglob("*"):
            name = path.name
            if (name == "failures" or name == "partial-attempts"
                    or name.startswith("raw-failed-attempt-")
                    or name.startswith("global-raw-failed-attempt-")):
                candidates.append(path)
        if not candidates:
            return
        run_match = re.match(r"\.(run-[0-9]{3,})-recovery$", self.recovery_path.name)
        if not run_match:
            raise IntegratedRunError("unsafe recovery directory name while archiving diagnostics")
        archive_root = self.recovery_path.parent / "archived"
        archive_root.mkdir(parents=True, exist_ok=True)
        archive = archive_root / (
            f"{run_match.group(1)}-recovery-diagnostics-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
            f"-{time.time_ns() % 1_000_000_000:09d}"
        )
        archive.mkdir(mode=0o700)
        for source in sorted(candidates, key=lambda item: len(item.parts)):
            if not source.exists():
                continue
            if source.is_symlink():
                raise IntegratedRunError(f"refusing to archive symlinked recovery diagnostic: {source}")
            relative = source.relative_to(self.path)
            target = archive / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)

    def __exit__(self, exc_type, exc, exc_traceback) -> bool:
        global LAST_WORK_DIR
        if exc_type is None:
            self._archive_recovery_diagnostics()
            remove_temporary_tree(self.path)
        else:
            self._write_failure_record(exc_type, exc, exc_traceback)
            if self.resume:
                LAST_WORK_DIR = self.path
                print(f"[Preservação] Recovery atualizado em {self.recovery_path}", flush=True)
                return False
            if self.recovery_path.exists() or self.recovery_path.is_symlink():
                raise IntegratedRunError(
                    f"refusing to replace preserved recovery artifacts: {self.recovery_path}"
                ) from exc
            self.recovery_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(self.path), str(self.recovery_path))
            os.chmod(self.recovery_path, 0o700)
            LAST_WORK_DIR = self.recovery_path
            print(f"[Preservação] Staging e diagnósticos preservados em {self.recovery_path}",
                  flush=True)
        return False


def remove_temporary_tree(path: Path) -> None:
    """Delete only a disposable work tree, including immutable RAW subdirectories."""
    global FINALIZATION_EVENTS, LAST_FINALIZATION_FAILURE
    started_ns = time.time_ns()
    try:
        if path.is_symlink():
            raise IntegratedRunError(f"refusing to recursively remove a symlinked temporary tree: {path}")
        if not path.exists():
            return
        for directory, child_dirs, _ in os.walk(path, topdown=True, followlinks=False):
            candidates = [Path(directory)] + [Path(directory) / name for name in child_dirs]
            for candidate in candidates:
                if candidate.is_symlink():
                    continue
                mode = stat.S_IMODE(candidate.stat().st_mode)
                wanted = mode | stat.S_IWUSR | stat.S_IXUSR
                if wanted != mode:
                    os.chmod(candidate, wanted)
        shutil.rmtree(path)
    except BaseException as exc:
        failure = {
            "operation": "remove disposable temporary tree",
            "path": filesystem_snapshot(path),
            "timestamp_before_ns": started_ns,
            "timestamp_after_ns": time.time_ns(),
            "elapsed_ns": time.time_ns() - started_ns,
            "exception_type": type(exc).__name__,
            "exception_repr": repr(exc),
            "errno": getattr(exc, "errno", None),
            "filename": getattr(exc, "filename", None),
            "filename2": getattr(exc, "filename2", None),
            "traceback": traceback.format_exc(),
        }
        LAST_FINALIZATION_FAILURE = failure
        if FINALIZATION_EVENTS is not None:
            FINALIZATION_EVENTS.append({**failure, "status": "FAIL"})
        raise


def preserve_partial_outputs(paths: list[Path], archive_root: Path, label: str) -> list[Path]:
    """Move incomplete deterministic outputs aside before recreating them on resume."""
    existing = [path for path in paths if path.exists() or path.is_symlink()]
    if not existing:
        return []
    archive = archive_root / "partial-attempts" / f"{label}-{time.time_ns()}"
    archive.mkdir(parents=True, mode=0o700)
    moved: list[Path] = []
    for index, source in enumerate(existing):
        if source.is_symlink() or not source.is_file():
            raise IntegratedRunError(
                f"refusing to replace unsafe partial output during recovery: {source}"
            )
        target = archive / f"{index:02d}-{source.name}"
        os.replace(source, target)
        moved.append(target)
    return moved


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def time_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def datetime_from_epoch_ns(value: int) -> datetime:
    seconds, nanos = divmod(value, 1_000_000_000)
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
        seconds=seconds, microseconds=nanos // 1_000
    )


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise IntegratedRunError(f"timestamp has no timezone: {value}")
    return parsed.astimezone(timezone.utc)


def run(args: list[str], *, env: dict[str, str] | None = None,
        cwd: Path = ROOT, check: bool = True,
        progress_label: str | None = None) -> subprocess.CompletedProcess[str]:
    if progress_label is None:
        result = subprocess.run(args, cwd=cwd, env=env, text=True,
                                capture_output=True, check=False)
    else:
        process = subprocess.Popen(args, cwd=cwd, env=env, text=True, bufsize=1,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout_parts: list[str] = []

        def drain_stdout() -> None:
            assert process.stdout is not None
            stdout_parts.extend(process.stdout)

        stdout_thread = threading.Thread(target=drain_stdout, daemon=True)
        stdout_thread.start()
        stderr_parts: list[str] = []
        assert process.stderr is not None
        for line in process.stderr:
            stderr_parts.append(line)
            print(f"[{progress_label}] {line}", end="", file=sys.stderr, flush=True)
        return_code = process.wait()
        stdout_thread.join()
        result = subprocess.CompletedProcess(args, return_code,
                                             "".join(stdout_parts), "".join(stderr_parts))
    if check and result.returncode:
        raise IntegratedRunError(
            f"command failed ({result.returncode}): {' '.join(args)}\n"
            f"stdout: {result.stdout[-4000:]}\nstderr: {result.stderr[-4000:]}"
        )
    return result


def json_output(result: subprocess.CompletedProcess[str], label: str) -> dict[str, Any]:
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise IntegratedRunError(f"{label} did not return JSON: {result.stdout[-2000:]}") from exc
    if not isinstance(value, dict):
        raise IntegratedRunError(f"{label} JSON must be an object")
    return value


def redact_diagnostic_text(value: str, env: Mapping[str, str]) -> str:
    """Remove credential values before preserving subprocess diagnostics."""
    for key, secret in env.items():
        normalized = key.upper()
        if secret and any(marker in normalized for marker in
                          ("TOKEN", "API_KEY", "SECRET", "PASSWORD")):
            value = value.replace(secret, "[REDACTED]")
    return value


def progress(message: str) -> None:
    print(f"[Experimento] {message}", file=sys.stderr, flush=True)


def git_state() -> tuple[str, str, str]:
    branch = run(["git", "branch", "--show-current"]).stdout.strip()
    commit = run(["git", "rev-parse", "HEAD"]).stdout.strip()
    status = run(["git", "status", "--porcelain"]).stdout
    return branch, commit, status


def load_env_file(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def run_script(path: Path, *arguments: str, output_path: Path | None = None,
               env: dict[str, str] | None = None) -> dict[str, Any]:
    result = run([sys.executable, str(path), *arguments], env=env)
    value = json_output(result, path.name)
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    return value


def check_no_residual_fault_state(kubectl: str, context: str, namespace: str,
                                  backend: str = "kind") -> dict[str, Any]:
    chaos = run([kubectl, "--context", context, "get", "stresschaos,networkchaos",
                 "--all-namespaces", "-o", "json"], check=False)
    if chaos.returncode:
        raise IntegratedRunError(f"cannot inspect Chaos Mesh state: {chaos.stderr.strip()}")
    if json.loads(chaos.stdout).get("items"):
        raise IntegratedRunError("residual StressChaos/NetworkChaos resource exists")
    pod_network = run([kubectl, "--context", context, "get", "podnetworkchaos",
                       "--all-namespaces", "-o", "json"], check=False)
    if pod_network.returncode:
        raise IntegratedRunError(f"cannot inspect PodNetworkChaos state: {pod_network.stderr.strip()}")
    pod_network_items = json.loads(pod_network.stdout).get("items", [])
    nonempty_pod_network = [
        f"{item.get('metadata', {}).get('namespace')}/{item.get('metadata', {}).get('name')}"
        for item in pod_network_items if item.get("spec")
    ]
    if nonempty_pod_network:
        raise IntegratedRunError(
            f"PodNetworkChaos resources contain active configuration: {nonempty_pod_network}"
        )
    try:
        network_effect = verify_checkout_network_effect_absent(
            kubectl, context, backend=backend
        )
    except Exception as exc:
        raise IntegratedRunError(f"cannot prove checkout network fault cleanup: {exc}") from exc
    pods = json_output(run([kubectl, "--context", context, "-n", namespace,
                            "get", "pods", "-l", "app=paymentservice", "-o", "json"]),
                       "paymentservice Pods").get("items", [])
    if not pods:
        raise IntegratedRunError("paymentservice has no Pods for F4-hook preflight")
    for pod in pods:
        name = pod["metadata"]["name"]
        result = run([kubectl, "--context", context, "-n", namespace, "exec", name,
                      "-c", "server", "--", "sh", "-c",
                      'test ! -e /tmp/tcc-faults/payment-charge-exception'], check=False)
        if result.returncode:
            raise IntegratedRunError(f"F4 flag is present or unreadable in {name}")
    return {
        "stresschaos_networkchaos_count": 0,
        "podnetworkchaos_count": len(pod_network_items),
        "empty_podnetworkchaos_objects": nonempty_pod_network == [],
        "checkout_network_effect": network_effect,
        "f4_flags_absent": True,
    }


def check_jaeger_persistence(kubectl: str, context: str, backend: str = "kind") -> dict[str, Any]:
    # The local Kind profile is intentionally small; the DOKS overlay allocates
    # larger Badger PVCs and memory limits. Validate the profile actually
    # deployed instead of applying Kind's resource values to every backend.
    profiles = {
        "kind": {"memory": "512Mi", "capacity": "1Gi"},
        "doks": {"memory": "5Gi", "capacity": "50Gi"},
    }
    if backend not in profiles:
        raise IntegratedRunError(f"unsupported backend for Jaeger persistence check: {backend}")
    expected = profiles[backend]
    result: dict[str, Any] = {}
    for side in ("a", "b"):
        namespace = f"observability-{side}"
        name = f"jaeger-{side}"
        deployment = json_output(run([
            kubectl, "--context", context, "-n", namespace,
            "get", "deployment", name, "-o", "json",
        ]), f"{name} deployment")
        template = deployment["spec"]["template"]["spec"]
        container = next((item for item in template.get("containers", [])
                          if item.get("name") == "jaeger"), None)
        if container is None:
            raise IntegratedRunError(f"{name} container is missing")
        env = {item["name"]: item.get("value") for item in container.get("env", [])}
        args = container.get("args", [])
        claim = f"jaeger-{side}-traces"
        if env.get("SPAN_STORAGE_TYPE") != "badger":
            raise IntegratedRunError(f"{name} is not configured for Badger storage")
        required_args = {
            "--badger.ephemeral=false",
            "--badger.directory-value=/badger/data",
            "--badger.directory-key=/badger/key",
            "--badger.span-store-ttl=168h0m0s",
            "--badger.consistency=true",
        }
        if not required_args.issubset(set(args)):
            raise IntegratedRunError(f"{name} Badger args differ from the frozen config: {args}")
        if not any(volume.get("name") == "trace-storage"
                   and volume.get("persistentVolumeClaim", {}).get("claimName") == claim
                   for volume in template.get("volumes", [])):
            raise IntegratedRunError(f"{name} does not use its dedicated PVC {claim}")
        if not any(mount.get("name") == "trace-storage" and mount.get("mountPath") == "/badger"
                   for mount in container.get("volumeMounts", [])):
            raise IntegratedRunError(f"{name} Badger directory is not mounted persistently")
        memory = container.get("resources", {}).get("limits", {}).get("memory")
        if memory != expected["memory"]:
            raise IntegratedRunError(
                f"{name} memory limit is unexpected for {backend}: {memory}; "
                f"expected {expected['memory']}"
            )
        pvc = json_output(run([
            kubectl, "--context", context, "-n", namespace,
            "get", "pvc", claim, "-o", "json",
        ]), f"{claim} PVC")
        if pvc.get("status", {}).get("phase") != "Bound":
            raise IntegratedRunError(f"{claim} is not Bound: {pvc.get('status', {}).get('phase')}")
        requested = pvc.get("spec", {}).get("resources", {}).get("requests", {}).get("storage")
        if requested != expected["capacity"]:
            raise IntegratedRunError(
                f"{claim} capacity is unexpected for {backend}: {requested}; "
                f"expected {expected['capacity']}"
            )
        pod_status = json_output(run([
            kubectl, "--context", context, "-n", namespace,
            "get", "pods", "-l", f"app={name}", "-o", "json",
        ]), f"{name} pods")
        ready_pods = [pod for pod in pod_status.get("items", [])
                      if pod.get("status", {}).get("phase") == "Running"
                      and all(status.get("ready") for status in
                              pod.get("status", {}).get("containerStatuses", []))]
        if len(ready_pods) != 1:
            raise IntegratedRunError(f"{name} does not have exactly one Ready Pod")
        result[side.upper()] = {
            "storage": "badger",
            "pvc": claim,
            "pvc_phase": "Bound",
            "capacity": requested,
            "memory_limit": memory,
            "pod": ready_pods[0]["metadata"]["name"],
            "restart_count": ready_pods[0]["status"]["containerStatuses"][0].get("restartCount", 0),
        }
    return result


def _validate_experiment_branch(branch: str, backend: str) -> None:
    allowed_branches = {"experiment-v2"}
    if backend == "doks":
        allowed_branches.add("experiment-v2-doks")
    if branch not in allowed_branches:
        expected = " or ".join(sorted(allowed_branches))
        raise IntegratedRunError(
            f"backend {backend!r} requires branch {expected}; got {branch!r}"
        )


def preflight(output: Path, branch: str, commit: str, envvars: dict[str, str]) -> dict[str, Any]:
    backend = os.environ.get("EXPERIMENT_BACKEND", "kind")
    _validate_experiment_branch(branch, backend)
    if not commit or len(commit) != 40:
        raise IntegratedRunError("HEAD is not a full Git revision")
    _, _, status = git_state()
    if status.strip():
        raise IntegratedRunError(f"working tree is dirty:\n{status}")
    env = os.environ.copy()
    env.update(envvars)
    checks = {}
    output.mkdir(parents=True, exist_ok=True)
    for name, script in (
        ("environment", ROOT / "scripts/experiment/environment/verify.sh"),
        ("scenario_a", ROOT / "scripts/experiment/observability-a/verify.sh"),
        ("scenario_b", ROOT / "scripts/experiment/observability-b/verify.sh"),
    ):
        progress(f"Preflight: verificando {name}.")
        result = run(["bash", str(script)], env=env)
        checks[name] = {"status": "PASS", "stdout": result.stdout[-4000:]}
        progress(f"Preflight: {name} PASS.")
    provenance_path = output / "deployment-provenance.json"
    progress("Preflight: verificando provenance Git → imagem → Pods (10 serviços).")
    provenance = run_script(PROVENANCE_VALIDATOR, "--output", str(provenance_path), env=env)
    if provenance.get("status") != "PASS" or provenance.get("validated_service_count") != 10:
        raise IntegratedRunError(f"deployment provenance gate failed: {provenance}")
    checks["deployment_provenance"] = {"status": "PASS", "services": 10}
    progress("Preflight: deployment provenance 10/10 PASS.")
    cluster = envvars["KIND_CLUSTER_NAME"]
    context = os.environ.get("EXPERIMENT_KUBECTL_CONTEXT", f"kind-{cluster}")
    progress("Preflight: verificando Jaeger Badger/PVC A/B.")
    checks["jaeger_persistence"] = check_jaeger_persistence(
        env.get("KUBECTL_BIN", "kubectl"), context, backend
    )
    progress("Preflight: Jaeger Badger/PVC PASS; verificando ausência de faults residuais.")
    checks["residual_fault_state"] = check_no_residual_fault_state(
        env.get("KUBECTL_BIN", "kubectl"), context, envvars["SUT_NAMESPACE"], backend
    )
    checks["residual_fault_state"]["status"] = "PASS"
    progress("Preflight: nenhum Chaos residual; ambiente pronto.")
    return {"branch": branch, "tested_commit": commit, "working_tree_clean": True,
            "checks": checks, "deployment_provenance": provenance}


def run_normal_workload_with_forward(envvars: dict[str, str], env: dict[str, str],
                                     output_path: Path | None,
                                     workload_arguments: tuple[str, ...] = ()) -> dict[str, Any]:
    port = 18080
    process = subprocess.Popen(
        [env.get("KUBECTL_BIN", "kubectl"), "--context", os.environ.get("EXPERIMENT_KUBECTL_CONTEXT", f"kind-{envvars['KIND_CLUSTER_NAME']}"),
         "-n", envvars["SUT_NAMESPACE"], "port-forward", "service/frontend", f"{port}:80"],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                detail = process.stdout.read() if process.stdout else ""
                raise IntegratedRunError(f"normal workload port-forward exited: {detail}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/_healthz", timeout=1):
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.2)
        else:
            raise IntegratedRunError("normal workload port-forward readiness timed out")
        summary = run_script(WORKLOAD, "--base-url", f"http://127.0.0.1:{port}",
                             *workload_arguments, output_path=output_path, env=env)
        return summary
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout:
            process.stdout.close()


def start_prometheus_forward(envvars: dict[str, str], env: dict[str, str], side: str
                             ) -> tuple[subprocess.Popen[str], Any, int]:
    namespace = f"observability-{side.lower()}"
    service = f"prometheus-{side.lower()}"
    remote_port = 9090
    local_port = reserve_local_port()
    output = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
    process = subprocess.Popen(
        [env.get("KUBECTL_BIN", "kubectl"), "--context",
         os.environ.get("EXPERIMENT_KUBECTL_CONTEXT", f"kind-{envvars['KIND_CLUSTER_NAME']}"), "-n", namespace, "port-forward",
         f"service/{service}", f"{local_port}:{remote_port}"],
        cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_for_forward(process, output, local_port, remote_port, time.monotonic() + 20)
    except RawCollectionError as exc:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        output.close()
        raise IntegratedRunError(f"Prometheus {side} port-forward failed: {exc}") from exc
    return process, output, local_port


def fresh_prometheus_instances(response: dict[str, Any], after_epoch: float,
                               identity_label: str) -> dict[str, float]:
    if response.get("status") != "success":
        raise IntegratedRunError(f"Prometheus instant query failed: {response}")
    fresh: dict[str, float] = {}
    for series in response.get("data", {}).get("result", []):
        labels = series.get("metric", {})
        identity = labels.get(identity_label)
        value = series.get("value")
        if not identity or not isinstance(value, list) or len(value) != 2:
            continue
        try:
            sample_timestamp = float(value[1])
        except (TypeError, ValueError):
            continue
        if sample_timestamp > after_epoch:
            fresh[str(identity)] = max(fresh.get(str(identity), 0.0), sample_timestamp)
    return fresh


def query_prometheus_instant(port: int, expression: str) -> dict[str, Any]:
    url = query_url(f"http://127.0.0.1:{port}", "/api/v1/query", {"query": expression})
    try:
        status, body = request_bytes(url, timeout=3)
        if status != 200:
            raise IntegratedRunError(f"HTTP {status} from Prometheus instant query")
        return json.loads(body)
    except (RawCollectionError, json.JSONDecodeError) as exc:
        raise IntegratedRunError(f"Prometheus instant query failed: {exc}") from exc


def duration_baseline_expressions() -> dict[str, dict[str, str]]:
    return {
        "A": {
            "count": 'timestamp(tcc_conventional_request_duration_seconds_count{service_name="checkoutservice",operation="/hipstershop.CheckoutService/PlaceOrder",status_code="OK"})',
            "sum": 'timestamp(tcc_conventional_request_duration_seconds_sum{service_name="checkoutservice",operation="/hipstershop.CheckoutService/PlaceOrder",status_code="OK"})',
        },
        "B": {
            "count": 'timestamp(otel_rpc_server_call_duration_seconds_count{exported_job="checkoutservice",rpc_method="hipstershop.CheckoutService/PlaceOrder",rpc_response_status_code="OK"})',
            "sum": 'timestamp(otel_rpc_server_call_duration_seconds_sum{exported_job="checkoutservice",rpc_method="hipstershop.CheckoutService/PlaceOrder",rpc_response_status_code="OK"})',
        },
    }


def wait_for_duration_baseline(envvars: dict[str, str], env: dict[str, str],
                               warmup_finished_at: str, timeout: float = 90.0
                               ) -> dict[str, Any]:
    after_epoch = parse_time(warmup_finished_at).timestamp()
    forwards: list[tuple[subprocess.Popen[str], Any]] = []
    ports: dict[str, int] = {}
    try:
        for side in ("A", "B"):
            process, output, port = start_prometheus_forward(envvars, env, side)
            forwards.append((process, output))
            ports[side] = port
            try:
                readiness(f"http://127.0.0.1:{port}/-/ready", time.monotonic() + 20)
            except RawCollectionError as exc:
                raise IntegratedRunError(f"Prometheus {side} readiness failed: {exc}") from exc

        expressions = duration_baseline_expressions()
        deadline = time.monotonic() + timeout
        next_progress_at = time.monotonic() + 15
        last_observation: dict[str, Any] = {}
        while time.monotonic() < deadline:
            observations: dict[str, Any] = {}
            ready = True
            for side in ("A", "B"):
                identity_label = "pod" if side == "A" else "exported_instance"
                observations[side] = {}
                for concept, expression in expressions[side].items():
                    response = query_prometheus_instant(ports[side], expression)
                    instances = fresh_prometheus_instances(response, after_epoch, identity_label)
                    observations[side][concept] = {
                        "query": expression,
                        "identity_label": identity_label,
                        "fresh_instances": instances,
                    }
                    if not instances:
                        ready = False
                count_ids = set(observations[side]["count"]["fresh_instances"])
                sum_ids = set(observations[side]["sum"]["fresh_instances"])
                common_ids = sorted(count_ids & sum_ids)
                observations[side]["common_instances"] = common_ids
                if not common_ids:
                    ready = False
            last_observation = observations
            if ready:
                return {
                    "status": "PASS",
                    "metric_boundary": "checkoutservice PlaceOrder server duration count and sum",
                    "warmup_finished_at": warmup_finished_at,
                    "sample_timestamp_must_be_after_epoch": after_epoch,
                    "ready_at": time_text(utc_now()),
                    "scenarios": observations,
                }
            if time.monotonic() >= next_progress_at:
                progress("Workload normal: aguardando amostras recentes de duração em Prometheus A/B.")
                next_progress_at = time.monotonic() + 15
            time.sleep(1.0)
        raise IntegratedRunError(
            "Prometheus A/B did not expose fresh PlaceOrder duration count+sum samples "
            f"from one instance after warmup within {timeout:g}s: {last_observation}"
        )
    finally:
        for process, _ in forwards:
            process.terminate()
        for process, output in forwards:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            output.close()


def run_normal_baseline(envvars: dict[str, str], env: dict[str, str],
                        output_path: Path) -> dict[str, Any]:
    progress("Workload normal: warm-up.")
    warmup = run_normal_workload_with_forward(
        envvars, env, None, ("--steady-flows", "0")
    )
    if warmup.get("status") != "PASS" or not warmup.get("warmup"):
        raise IntegratedRunError(f"normal workload warmup failed: {warmup}")
    progress("Workload normal: warm-up concluído; aguardando métricas frescas A/B.")
    baseline_readiness = wait_for_duration_baseline(
        envvars, env, warmup["warmup_finished_at"]
    )
    progress("Workload normal: métricas de duração prontas; iniciando workload medido.")
    measured = run_normal_workload_with_forward(
        envvars, env, None, ("--warmup-flows", "0")
    )
    if measured.get("status") != "PASS" or not measured.get("steady"):
        raise IntegratedRunError(f"normal measured workload failed: {measured}")
    progress("Workload normal: carga medida concluída.")
    summary = {
        "status": "PASS",
        "base_url": measured["base_url"],
        "started_at": measured["steady_started_at"],
        "measurement_started_at": measured["steady_started_at"],
        "warmup_started_at": warmup["started_at"],
        "warmup_finished_at": warmup["warmup_finished_at"],
        "finished_at": measured["finished_at"],
        "configuration": {
            **measured["configuration"],
            "warmup_flows": warmup["configuration"]["warmup_flows"],
            "steady_flows": measured["configuration"]["steady_flows"],
        },
        "warmup": warmup["warmup"],
        "steady": measured["steady"],
        "successful_warmup_flows": warmup["successful_warmup_flows"],
        "successful_steady_flows": measured["successful_steady_flows"],
        "baseline_readiness": baseline_readiness,
    }
    output_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


def collect(raw: Path, start: str, end: str, record: Path,
            physical_commit: str, collector_commit: str,
            envvars: dict[str, str], env: dict[str, str],
            start_ns: int | None = None, end_ns: int | None = None) -> dict[str, Any]:
    args = [sys.executable, str(COLLECTOR), "--output-dir", str(raw), "--start", start,
            "--end", end, "--context", os.environ.get("EXPERIMENT_KUBECTL_CONTEXT", f"kind-{envvars['KIND_CLUSTER_NAME']}"),
            "--collector-commit", collector_commit,
            "--application-image-source-fingerprint", physical_commit,
            "--workload-record", str(record), "--step", "1s", "--limit", "5000",
            "--trace-limit", "10000", "--drain-seconds", "20"]
    if (start_ns is None) != (end_ns is None):
        raise IntegratedRunError("exact RAW bounds must include both start_ns and end_ns")
    if start_ns is not None and end_ns is not None:
        args.extend(["--start-ns", str(start_ns), "--end-ns", str(end_ns)])
    progress(f"RAW: iniciando coleta ({raw.name}).")
    result = run(args, env=env, progress_label="RAW")
    report = json_output(result, "RAW collector")
    trace_query_diagnostics = []
    for line in result.stderr.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event") in {
            "raw_backend_query", "TRACE_QUERY_START", "TRACE_QUERY_COMPLETE", "TRACE_QUERY_FAILED",
            "TRACE_QUERY_RETRY", "LOKI_QUERY_START", "LOKI_QUERY_COMPLETE",
            "LOKI_QUERY_SATURATED", "LOKI_QUERY_RETRY", "LOKI_QUERY_FAILED",
        }:
            trace_query_diagnostics.append(event)
    if report.get("status") != "PASS":
        raise IntegratedRunError(f"RAW collection failed: {report}")
    progress("RAW: coleta concluída; verificando hashes nativos.")
    verify = run([sys.executable, str(COLLECTOR), "--verify-existing", str(raw)], env=env)
    verification = json_output(verify, "RAW integrity verifier")
    if verification.get("status") != "PASS":
        raise IntegratedRunError(f"RAW integrity failed: {verification}")
    progress("RAW: integridade verificada.")
    return {
        "collection": report,
        "integrity": verification,
        "query_diagnostics": trace_query_diagnostics,
    }


def build_dataset(raw: Path, destination: Path, env: dict[str, str]) -> dict[str, Any]:
    progress(f"Builder: construindo Dataset A/B para {raw.name}.")
    result = run([sys.executable, str(BUILDER), "--raw", str(raw), "--output-dir", str(destination)], env=env)
    report = json_output(result, "Dataset Builder")
    if report.get("status") != "PASS":
        raise IntegratedRunError(f"Dataset Builder failed: {report}")
    progress(f"Builder: Dataset A/B concluído para {raw.name}.")
    return report


def build_input(dataset: Path, output: Path, provenance: Path,
                env: dict[str, str]) -> dict[str, Any]:
    result = run([sys.executable, str(RCA_BUILDER), "--dataset", str(dataset),
                  "--output", str(output), "--provenance", str(provenance)], env=env)
    report = json_output(result, "RCA Input builder")
    if report.get("status") != "PASS":
        raise IntegratedRunError(f"RCA Input contract failed: {report}")
    return report


def facts_from(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != "1.0" or not isinstance(data.get("facts"), list):
        raise IntegratedRunError(f"invalid Dataset {path}")
    return data["facts"]


def validate_fault_facts(fault: str, facts_a: list[dict[str, Any]],
                         facts_b: list[dict[str, Any]],
                         baseline_a: list[dict[str, Any]] | None = None,
                         baseline_b: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    def select(facts, predicate):
        return [item for item in facts if predicate(item)]
    def edge_to(item: dict[str, Any], target: str) -> bool:
        if str(item.get("target", "")).lower() == target.lower():
            return True
        # Scenario A's conventional client span encodes the peer in its native RPC
        # method name (for example hipstershop.PaymentService/Charge).
        operation = str(item.get("operation", "")).lower()
        compact_target = target.lower().removesuffix("service")
        return compact_target in operation
    evidence: dict[str, Any] = {"fault": fault, "scenarios": {}}
    for side, facts in (("A", facts_a), ("B", facts_b)):
        if fault == "F1":
            cpu = select(facts, lambda x: x.get("signal") == "metric" and
                         x.get("metric") == "cpu_utilization" and x.get("service") == "checkoutservice" and
                         x.get("availability") == "OBSERVED")
            duration = select(facts, lambda x: x.get("signal") == "metric" and
                              x.get("metric") == "request_duration" and x.get("service") == "checkoutservice" and
                              x.get("value", {}).get("availability") == "OBSERVED")
            baseline = baseline_a if side == "A" else baseline_b
            baseline_cpu = select(baseline or [], lambda x: x.get("metric") == "cpu_utilization" and
                                  x.get("service") == "checkoutservice" and x.get("availability") == "OBSERVED")
            baseline_duration = select(baseline or [], lambda x: x.get("metric") == "request_duration" and
                                        x.get("service") == "checkoutservice" and
                                        x.get("value", {}).get("availability") == "OBSERVED")
            cpu_value = max((x["value"] for x in cpu if isinstance(x.get("value"), (int, float))), default=None)
            normal_cpu = max((x["value"] for x in baseline_cpu if isinstance(x.get("value"), (int, float))), default=None)
            fault_by_operation = {
                x.get("operation"): x["value"]["mean_seconds"] for x in duration
                if x.get("operation") and isinstance(x.get("value", {}).get("mean_seconds"), (int, float))
            }
            baseline_by_operation = {
                x.get("operation"): x["value"]["mean_seconds"] for x in baseline_duration
                if x.get("operation") and isinstance(x.get("value", {}).get("mean_seconds"), (int, float))
            }
            degraded_operations = {
                operation: {"fault": fault_by_operation[operation], "normal": baseline_by_operation[operation]}
                for operation in fault_by_operation.keys() & baseline_by_operation.keys()
                if fault_by_operation[operation] > baseline_by_operation[operation]
            }
            if cpu_value is None or normal_cpu is None or cpu_value <= normal_cpu:
                raise IntegratedRunError(f"{fault}/{side}: checkoutservice CPU did not exceed normal baseline")
            if not degraded_operations:
                raise IntegratedRunError(f"{fault}/{side}: checkoutservice request duration did not exceed normal baseline")
            evidence["scenarios"][side] = {"cpu_cores": cpu_value, "normal_cpu_cores": normal_cpu,
                                            "request_duration_degraded_operations": degraded_operations,
                                            "status": "PASS"}
        elif fault == "F2":
            spans = select(facts, lambda x: x.get("signal") == "trace" and x.get("service") == "checkoutservice" and
                           x.get("kind") == "CLIENT" and edge_to(x, "paymentservice"))
            durations = [x.get("duration_ms") for x in spans if isinstance(x.get("duration_ms"), (int, float))]
            if not durations or max(durations) < 100:
                raise IntegratedRunError(f"{fault}/{side}: checkoutservice->paymentservice latency < 100ms or absent")
            evidence["scenarios"][side] = {"edge_span_count": len(spans), "max_duration_ms": max(durations), "status": "PASS"}
        elif fault in {"F3", "F5"}:
            service, target = (("checkoutservice", "paymentservice") if fault == "F3"
                               else ("cartservice", "redis-cart"))
            spans = select(facts, lambda x: x.get("signal") == "trace" and x.get("service") == service and
                           edge_to(x, target) and x.get("outcome") == "ERROR")
            if not spans:
                raise IntegratedRunError(f"{fault}/{side}: failed dependency edge {service}->{target} absent")
            evidence["scenarios"][side] = {"error_edge_span_count": len(spans), "status": "PASS"}
        elif fault == "F4":
            logs = select(facts, lambda x: x.get("signal") == "log" and x.get("service") == "paymentservice" and
                          x.get("message") == "Payment charge failed" and x.get("severity") == "ERROR")
            spans = select(facts, lambda x: x.get("signal") == "trace" and x.get("service") == "paymentservice" and
                           "Charge" in x.get("operation", "") and x.get("kind") == "SERVER" and x.get("outcome") == "ERROR")
            if not logs or not spans:
                raise IntegratedRunError(f"{fault}/{side}: Charge error log/span missing")
            if side == "A" and any({"trace_id", "span_id"} & set(log) for log in logs):
                raise IntegratedRunError("F4/A conventional log unexpectedly has trace correlation")
            if side == "B" and not all(
                    any(log.get("trace_id") == span.get("trace_id") and
                        log.get("span_id") == span.get("span_id") for span in spans)
                    for log in logs):
                raise IntegratedRunError("F4/B log does not correlate to a real Charge error span")
            evidence["scenarios"][side] = {"error_log_count": len(logs), "error_charge_span_count": len(spans),
                                            "log_trace_correlated": side == "B", "status": "PASS"}
    return evidence


def verify_gt(fault: str, gt_path: Path) -> dict[str, Any]:
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    expected_type, expected_location, expected_kind = FAULTS[fault]
    if (gt.get("fault_type") != expected_type or gt.get("root_location", {}).get("value") != expected_location or
            gt.get("root_location", {}).get("kind") != expected_kind or gt.get("status") != "RECOVERED" or
            gt.get("execution_eligible") is not True):
        raise IntegratedRunError(f"{fault}: independent Ground Truth is invalid/ineligible: {gt}")
    if parse_time(gt["confirmed_start"]) >= parse_time(gt["confirmed_end"]):
        raise IntegratedRunError(f"{fault}: invalid Ground Truth time interval")
    return gt


def external_inventory_paths(root: Path) -> list[Path]:
    """List every regular artifact except this inventory's own root hash list."""
    root_hash_manifest = root / "hashes.sha256"
    return sorted(
        path for path in root.rglob("*")
        if path.is_file() and path != root_hash_manifest
    )


def hash_inventory(root: Path) -> list[dict[str, Any]]:
    entries = []
    for path in external_inventory_paths(root):
        data = observe_filesystem("read inventory member", path, path.read_bytes)
        entries.append({"path": path.relative_to(root).as_posix(), "sha256": hashlib.sha256(data).hexdigest(),
                        "bytes": len(data)})
    return entries


def verify_hash_manifest(root: Path) -> int:
    hash_path = root / "hashes.sha256"
    if not hash_path.is_file():
        raise IntegratedRunError(f"missing hash manifest: {hash_path}")
    expected = {}
    hash_text = observe_filesystem(
        "read external hash manifest", hash_path,
        lambda: hash_path.read_text(encoding="utf-8"),
    )
    for line in hash_text.splitlines():
        digest, relative = line.split("  ", 1)
        expected[relative] = digest
    actual = {path.relative_to(root).as_posix(): path for path in external_inventory_paths(root)}
    if actual.keys() != expected.keys():
        raise IntegratedRunError(
            f"artifact inventory mismatch under {root}: "
            f"unlisted={sorted(actual.keys() - expected.keys())}, "
            f"missing={sorted(expected.keys() - actual.keys())}"
        )
    mismatches = [relative for relative, path in actual.items()
                  if hashlib.sha256(observe_filesystem(
                      "verify inventory member", path, path.read_bytes
                  )).hexdigest() != expected[relative]]
    if mismatches:
        raise IntegratedRunError(f"artifact hashes mismatch under {root}: {mismatches}")
    return len(expected)


def verify_global_raw_hashes(root: Path) -> int:
    hash_path = root / "global-raw-hashes.sha256"
    if not hash_path.is_file():
        raise IntegratedRunError("global RAW collection hash list is missing")
    entries = {}
    for line in hash_path.read_text(encoding="utf-8").splitlines():
        try:
            digest, relative = line.split("  ", 1)
        except ValueError as exc:
            raise IntegratedRunError(f"invalid global RAW hash entry: {line!r}") from exc
        relative_path = Path(relative)
        if (not relative or relative_path.is_absolute() or ".." in relative_path.parts
                or relative in entries):
            raise IntegratedRunError(f"invalid or duplicate global RAW path: {relative!r}")
        path = root / relative
        if relative == "manifest.json":
            path = root / "global-raw-manifest.json"
        if (path.is_symlink() or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
            raise IntegratedRunError(f"global RAW hash mismatch: {relative}")
        entries[relative] = digest

    manifest_path = root / "global-raw-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegratedRunError(f"invalid global RAW manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise IntegratedRunError("global RAW manifest must be a JSON object")
    declared = {}
    for section in ("native_responses", "control_artifacts"):
        artifacts = manifest.get(section)
        if not isinstance(artifacts, list):
            raise IntegratedRunError(f"global RAW manifest has invalid {section}")
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                raise IntegratedRunError(f"global RAW manifest has invalid {section} entry")
            relative = artifact.get("path")
            digest = artifact.get("sha256")
            size = artifact.get("bytes")
            if (not isinstance(relative, str) or not relative or relative in declared
                    or not isinstance(digest, str) or not isinstance(size, int)):
                raise IntegratedRunError(f"global RAW manifest has invalid artifact metadata: {artifact}")
            declared[relative] = (digest, size)
    expected_paths = set(declared) | {"manifest.json"}
    if set(entries) != expected_paths:
        raise IntegratedRunError(
            "global RAW manifest/hash list inventory mismatch: "
            f"unlisted={sorted(set(entries) - expected_paths)}, "
            f"missing={sorted(expected_paths - set(entries))}"
        )
    for relative, (digest, size) in declared.items():
        path = root / relative
        if (entries[relative] != digest or path.is_symlink() or not path.is_file()
                or path.stat().st_size != size):
            raise IntegratedRunError(f"global RAW manifest mismatch: {relative}")
    return len(entries)


def package_global_raw(global_raw: Path, staging: Path) -> int:
    """Copy the complete native RAW bundle into results staging without rewriting it."""
    for directory in ("datasetA", "datasetB", "control"):
        source = global_raw / directory
        if not source.is_dir():
            raise IntegratedRunError(f"global RAW directory is missing: {source}")
        shutil.copytree(source, staging / directory, copy_function=shutil.copy2)
    shutil.copy2(global_raw / "manifest.json", staging / "global-raw-manifest.json")
    shutil.copy2(global_raw / "hashes.sha256", staging / "global-raw-hashes.sha256")
    return verify_global_raw_hashes(staging)


def raw_log_sample(bundle: Path, side: str, predicate) -> dict[str, Any] | None:
    for path in sorted((bundle / f"dataset{side}" / "logs").rglob("*.json")):
        response = json.loads(path.read_text(encoding="utf-8"))
        for stream in response.get("data", {}).get("result", []):
            for timestamp, line in stream.get("values", []):
                if predicate(stream.get("stream", {}), line):
                    return {"raw_file": path.relative_to(bundle).as_posix(),
                            "stream": stream.get("stream", {}),
                            "timestamp": timestamp, "line": line}
    return None


def raw_trace_sample(bundle: Path, side: str, predicate) -> dict[str, Any] | None:
    for path in trace_chunk_paths(bundle, side):
        response = json.loads(path.read_text(encoding="utf-8"))
        for trace in response.get("data", []):
            for span in trace.get("spans", []):
                process = (trace.get("processes", {}) or {}).get(span.get("processID"), {})
                if predicate(process.get("serviceName"), span):
                    return {"raw_file": path.relative_to(bundle).as_posix(),
                            "trace_id": trace.get("traceID"), "service": process.get("serviceName"),
                            "span": span}
    return None


def raw_metric_sample(bundle: Path, side: str) -> dict[str, Any] | None:
    response = json.loads((bundle / f"dataset{side}/metrics.json").read_text(encoding="utf-8"))
    for row in response.get("data", {}).get("result", []):
        if row.get("metric", {}).get("service_name") in {
                "frontend", "checkoutservice", "cartservice", "paymentservice"}:
            return row
    return None


def dataset_evidence(result_root: Path, fault_dir: str, side: str, fault: str,
                     signal: str) -> list[dict[str, Any]]:
    path = result_root / fault_dir / "dataset" / f"dataset-{side}.json"
    facts = json.loads(path.read_text(encoding="utf-8"))["facts"]
    if fault == "F4" and signal == "log":
        return [x for x in facts if x.get("signal") == "log" and x.get("service") == "paymentservice"
                and x.get("message") == "Payment charge failed"]
    if fault == "F4" and signal == "trace":
        return [x for x in facts if x.get("signal") == "trace" and x.get("service") == "paymentservice"
                and "Charge" in x.get("operation", "") and x.get("outcome") == "ERROR"]
    if fault == "F5" and signal == "trace":
        return [x for x in facts if x.get("signal") == "trace" and x.get("service") == "cartservice"
                and (x.get("target") == "redis-cart" or
                     "redis-cart" in str(x.get("operation", "")).lower())
                and x.get("outcome") == "ERROR"]
    if fault == "F5" and signal == "log":
        return [x for x in facts if x.get("signal") == "log" and x.get("service") == "cartservice"
                and ("RedisConnectionException" in x.get("message", "") or
                     "RedisConnectionException" in json.dumps(x.get("attributes", {})))]
    return []


def dataset_and_input_chain(result_root: Path, fault_dir: str, fault: str, side: str) -> dict[str, Any]:
    signal = "log" if fault == "F4" else "trace"
    ds_facts = dataset_evidence(result_root, fault_dir, side, fault, signal)
    input_path = result_root / fault_dir / f"rca-input-{side}.json"
    input_facts = json.loads(input_path.read_text(encoding="utf-8"))["evidence"]
    selected_ids = {fact["id"] for fact in ds_facts}
    return {"dataset_file": f"{fault_dir}/dataset/dataset-{side}.json",
            "dataset_evidence": ds_facts,
            "rca_input_file": f"{fault_dir}/rca-input-{side}.json",
            "rca_input_evidence": [fact for fact in input_facts if fact.get("id") in selected_ids]}


def write_hashes(root: Path) -> list[str]:
    lines = []
    for path in external_inventory_paths(root):
        data = observe_filesystem("read member while writing hash manifest", path, path.read_bytes)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {path.relative_to(root).as_posix()}")
    hash_path = root / "hashes.sha256"
    observe_filesystem(
        "write external hash manifest", hash_path,
        lambda: hash_path.write_text("\n".join(lines) + "\n"),
    )
    return lines


def create_audit_package(results: Path, execution: dict[str, Any], fault_results: dict[str, Any],
                         semantic: dict[str, Any], provenance: dict[str, Any],
                         audit_path: Path | None = None) -> dict[str, Any]:
    audit = audit_path or EXPERIMENT / "teste"
    if audit.exists() or audit.is_symlink():
        raise IntegratedRunError(f"audit package output already exists; refusing overwrite: {audit}")
    (audit / "faults").mkdir(parents=True)
    (audit / "samples").mkdir()
    (audit / "validation").mkdir()
    (audit / "validation/dataset-provenance").mkdir()
    global_raw = results
    for side in "AB":
        for signal in ("metrics", "logs", "traces"):
            if signal == "metrics":
                sample = raw_metric_sample(global_raw, side)
                sample_path = f"dataset{side}/metrics.json"
            elif signal == "logs":
                sample = raw_log_sample(global_raw, side, lambda _labels, _line: True)
                sample_path = "native backend log response"
            else:
                sample = raw_trace_sample(global_raw, side, lambda _service, _span: True)
                sample_path = "native backend trace response"
            if sample is None:
                raise IntegratedRunError(f"global RAW has no representative {signal} sample for {side}")
            (audit / f"samples/{signal}-{side}.json").write_text(
                json.dumps({"raw_file": sample_path, "sample": sample}, indent=2, sort_keys=True) + "\n")

    for fault, item in fault_results.items():
        fault_dir = item["result_directory"]
        result_dir = results / fault_dir
        ground_truth = json.loads((result_dir / "ground-truth.json").read_text(encoding="utf-8"))
        summary: dict[str, Any] = {
            "fault": fault, "fault_type": ground_truth["fault_type"],
            "location": ground_truth["root_location"], "confirmed_start": ground_truth["confirmed_start"],
            "confirmed_end": ground_truth["confirmed_end"],
            "recovery": ground_truth["recovery_confirmation"], "cleanup": item["status"],
            "raw_bundle": f"docs/experiment/results/{fault_dir}/raw",
            "dataset_files": {side: f"{fault_dir}/dataset/dataset-{side}.json" for side in "AB"},
            "rca_input_files": {side: f"{fault_dir}/rca-input-{side}.json" for side in "AB"},
            "validation": item["evidence"],
        }
        if fault in {"F4", "F5"}:
            chain = {}
            bundle = result_dir / "raw"
            for side in "AB":
                if fault == "F4":
                    raw_log = raw_log_sample(bundle, side, lambda labels, line:
                                             labels.get("service_name") == "paymentservice" and
                                             "Payment charge failed" in line)
                    raw_trace = raw_trace_sample(bundle, side, lambda service, span:
                                                 service == "paymentservice" and
                                                 "Charge" in str(span.get("operationName", "")) and
                                                 any(tag.get("key") in {"error", "result", "rpc.grpc.status_code"}
                                                     for tag in span.get("tags", [])))
                else:
                    raw_log = raw_log_sample(bundle, side, lambda labels, line:
                                             labels.get("service_name") == "cartservice" and
                                             "RedisConnectionException" in line)
                    raw_trace = raw_trace_sample(bundle, side, lambda service, span:
                                                 service == "cartservice" and
                                                 ("redis-cart" in str(span.get("operationName", "")).lower() or
                                                  any(tag.get("key") == "server.address" and tag.get("value") == "redis-cart"
                                                      for tag in span.get("tags", []))) and
                                                 any((tag.get("key") == "error" and tag.get("value") is True) or
                                                     (tag.get("key") == "result" and
                                                      str(tag.get("value", "")).upper() == "ERROR") or
                                                     (tag.get("key") in {"otel.status_code", "status.code"} and
                                                      str(tag.get("value", "")).upper() == "ERROR")
                                                     for tag in span.get("tags", [])))
                chain[side] = {"raw_application_log": raw_log, "raw_trace": raw_trace,
                               **dataset_and_input_chain(results, fault_dir, fault, side)}
                if (fault == "F4" and not raw_log) or not raw_trace:
                    raise IntegratedRunError(f"{fault}/{side}: audit package lacks required representative RAW evidence")
                if not chain[side]["dataset_evidence"] or not chain[side]["rca_input_evidence"]:
                    raise IntegratedRunError(f"{fault}/{side}: representative fact is missing from Dataset or RCA Input")
                source = result_dir / "dataset" / "provenance.json"
                shutil.copy2(source, audit / f"validation/dataset-provenance/{fault}-{side}.json")
            summary["representative_chain"] = chain
        (audit / f"faults/{fault}.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")

    provenance_summary = {}
    for fault, item in fault_results.items():
        provenance_summary[fault] = {
            side: f"validation/dataset-provenance/{fault}-{side}.json" for side in "AB"
        }
    (audit / "validation/dataset-provenance.json").write_text(
        json.dumps({"status": "PASS", "faults": provenance_summary}, indent=2, sort_keys=True) + "\n"
    )

    shutil.copy2(results / "execution.json", audit / "execution.json")
    (audit / "deployment-provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n")
    shutil.copy2(results / "semantic-validation.json", audit / "validation/semantic-coverage.json")
    shutil.copy2(results / "fault-validation.json", audit / "validation/fault-coverage.json")
    results_hash_path = results / "hashes.sha256"
    results_hashes = observe_filesystem("read results root hash manifest", results_hash_path,
                                        results_hash_path.read_bytes)
    (audit / "validation/artifact-integrity.json").write_text(json.dumps({
        "status": "PASS",
        "results_manifest_sha256": hashlib.sha256((results / "manifest.json").read_bytes()).hexdigest(),
        "results_hash_list_sha256": hashlib.sha256(results_hashes).hexdigest(),
        "results_hashed_file_count": len(results_hashes.decode("utf-8").splitlines()),
        "results_hashes_include_manifest": True,
        "audit_hashes_exclude_self": True,
    }, indent=2, sort_keys=True) + "\n")
    (audit / "validation/leakage.json").write_text(json.dumps({
        "status": "PASS", "rca_inputs_created_without_ground_truth": True,
        "scenario_label_in_payload": False, "model_invocations": 0,
        "evidence": "the input builder accepted Dataset only; each payload is an identity projection",
    }, indent=2, sort_keys=True) + "\n")
    raw_summary = {}
    for label, bundle, manifest_name, hashes_name in [
        ("normal", results / "normal-smoke/raw", "manifest.json", "hashes.sha256"),
        ("global", results, "global-raw-manifest.json", "global-raw-hashes.sha256"),
    ]:
        manifest = json.loads((bundle / manifest_name).read_text(encoding="utf-8"))
        raw_summary[label] = {"window": manifest["window"], "file_count": len(manifest.get("native_responses", [])),
                              "manifest_sha256": hashlib.sha256((bundle / manifest_name).read_bytes()).hexdigest(),
                              "hash_list_sha256": hashlib.sha256((bundle / hashes_name).read_bytes()).hexdigest()}
    for fault, item in fault_results.items():
        bundle = results / item["result_directory"] / "raw"
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        raw_summary[fault] = {"window": manifest["window"],
                              "manifest_sha256": hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest(),
                              "hash_list_sha256": hashlib.sha256((bundle / "hashes.sha256").read_bytes()).hexdigest()}
    (audit / "raw-summary.json").write_text(json.dumps(raw_summary, indent=2, sort_keys=True) + "\n")
    dataset_summary = {}
    for fault, item in fault_results.items():
        directory = results / item["result_directory"] / "dataset"
        manifests = {side: json.loads((directory / f"build-manifest.json").read_text()) for side in "AB"}
        dataset_summary[fault] = {side: manifests[side]["fact_counts"][side] for side in "AB"}
    (audit / "dataset-summary.json").write_text(json.dumps(dataset_summary, indent=2, sort_keys=True) + "\n")
    versions = load_env_file(VERSIONS)
    backend = os.environ.get("EXPERIMENT_BACKEND", "kind")
    environment = {"pinned": versions, "backend": backend,
                   "runtime": execution.get("runtime", {}),
                   "kubectl_client": json_output(run([os.environ.get("KUBECTL_BIN", "kubectl"),
                                                       "version", "--client", "-o", "json"]), "kubectl version")["clientVersion"],
                   "docker_server": run(["docker", "version", "--format", "{{.Server.Version}}"] ).stdout.strip()}
    if backend == "kind":
        environment["kind"] = run([os.environ.get("KIND_BIN", "kind"), "version"]).stdout.strip()
    (audit / "environment.json").write_text(json.dumps(environment, indent=2, sort_keys=True) + "\n")
    (audit / "README.md").write_text(
        "# Pacote de auditoria independente — experiment-v2\n\n"
        "Este pacote contém metadados de execução, hashes, amostras nativas e cadeias representativas F4/F5. "
        "O RAW completo permanece em `docs/experiment/results/`; as amostras apontam para seus arquivos de origem. "
        "Ground Truth aparece somente nos arquivos de auditoria de fault e não foi incluído nos RCA Inputs.\n\n"
        "`hashes.sha256` cobre todos os arquivos do pacote, exceto ele próprio. O manifest explica que os hashes dos "
        "bundles RAW completos estão nos próprios bundles e são referenciados em `raw-summary.json`. "
        "A integridade dos resultados é resumida em `validation/artifact-integrity.json`.\n"
    )
    package_manifest = {"format": "tcc-experiment-v2-independent-audit-v1",
                        "tested_commit": execution["tested_commit"],
                        "artifacts": hash_inventory(audit),
                        "raw_full_data_location": "docs/experiment/results/",
                        "hash_exclusion": "hashes.sha256 does not hash itself"}
    (audit / "manifest.json").write_text(json.dumps(package_manifest, indent=2, sort_keys=True) + "\n")
    package_hashes = write_hashes(audit)
    verify_hash_manifest(audit)
    package_size = sum(path.stat().st_size for path in audit.rglob("*") if path.is_file())
    if package_size > 25 * 1024 * 1024:
        raise IntegratedRunError(f"independent audit package exceeds preferred 25 MiB target: {package_size}")
    audit_hash_path = audit / "hashes.sha256"
    audit_hash_bytes = observe_filesystem("read audit root hash manifest", audit_hash_path,
                                          audit_hash_path.read_bytes)
    return {"status": "PASS", "path": str(audit), "bytes": package_size,
            "files_hashed": len(package_hashes), "hashes_sha256": hashlib.sha256(audit_hash_bytes).hexdigest()}


def finalize_results(staging: Path, output: Path, execution: dict[str, Any]) -> dict[str, Any]:
    if output.exists() or output.is_symlink():
        raise IntegratedRunError(f"results output already exists; refusing overwrite: {output}")
    manifest = {"format": "tcc-experiment-v2-integrated-results-v1", **execution,
                "artifacts": hash_inventory(staging)}
    (staging / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    lines = write_hashes(staging)
    verify_hash_manifest(staging)

    output.parent.mkdir(parents=True, exist_ok=True)
    publish_staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.publish-", dir=output.parent))
    try:
        shutil.copytree(staging, publish_staging, dirs_exist_ok=True, copy_function=shutil.copy2)
        verify_hash_manifest(publish_staging)
        if output.exists() or output.is_symlink():
            raise IntegratedRunError(f"results output appeared during publication: {output}")
        observe_filesystem("publish results directory", output,
                           lambda: os.replace(publish_staging, output))
    finally:
        if publish_staging.exists():
            remove_temporary_tree(publish_staging)
    manifest_hash_path = output / "manifest.json"
    root_hash_path = output / "hashes.sha256"
    return {"status": "PASS", "results": str(output), "files_hashed": len(lines),
            "manifest_sha256": hashlib.sha256(manifest_hash_path.read_bytes()).hexdigest(),
            "hash_list_sha256": hashlib.sha256(observe_filesystem(
                "read published results root hash manifest", root_hash_path, root_hash_path.read_bytes
            )).hexdigest()}


def final_stage_record(execution: dict[str, Any], fault_results: dict[str, Any],
                       audit: dict[str, Any]) -> tuple[dict[str, Any], str]:
    record = {
        "tested_commit": execution["tested_commit"],
        "branch": execution.get("branch", "experiment-v2"),
        "overall": "SUCCESS", "stages": {str(i): "PASS" for i in range(1, 13)},
        "faults": {fault: item["evidence"] for fault, item in fault_results.items()},
        "scientific_invariants": {"same_physical_execution": True, "diagnostic_coverage": True,
                                  "backend_isolation": True, "ground_truth_independent": True,
                                  "deployment_provenance": True, "raw_to_dataset_provenance": True,
                                  "dataset_to_rca_input_provenance": True,
                                  "experiment_metadata_leakage": False,
                                  "post_hoc_parity_fabrication": False},
        "results": "docs/experiment/results/", "audit_package": "docs/experiment/teste/",
        "audit_package_bytes": audit["bytes"], "audit_hash_entries": audit["files_hashed"],
        "llm_invocations": 0,
    }
    markdown = (
        "# Etapa 12 — validação integrada F1–F5\n\n"
        f"**SUCCESS.** Bateria executada no commit `{execution['tested_commit']}`; nenhuma chamada de LLM foi feita.\n\n"
        "- Resultados completos e RAW: [`results/`](../results/).\n"
        f"- Pacote independente: [`teste/`](../teste/), {audit['bytes']} bytes, hashes verificados.\n"
        "- F1–F5: fault confirmada pelo control plane, recuperação/cleanup, RAW, Dataset e RCA Input validados.\n"
        "- A/B observaram a mesma execução; os sinais nativos foram preservados, sem equalização post-hoc.\n"
        "- Ground Truth ficou fora dos RCA Inputs; proveniência e hashes foram verificados.\n"
        "- O histórico em `reports/` conserva blockers/incidentes reais das etapas de desenvolvimento.\n"
    )
    return record, markdown


def publish_finalization(scratch: Path, publication_root: Path, execution: dict[str, Any],
                         fault_results: dict[str, Any], audit: dict[str, Any]) -> dict[str, Any]:
    """Publish only after both packages pass their inventories; stage SUCCESS is last."""
    results = publication_root / "results"
    teste = publication_root / "teste"
    stages = publication_root / "stages"
    stage_md = stages / "12-final-experiment-validation.md"
    stage_json = stages / "12-final-experiment-validation.json"
    if any(path.exists() or path.is_symlink() for path in (results, teste, stage_md, stage_json)):
        raise IntegratedRunError("canonical result, audit, or SUCCESS stage path already exists")

    scratch_results = scratch / "results"
    scratch_teste = scratch / "teste"
    if verify_hash_manifest(scratch_results) != len((scratch_results / "hashes.sha256").read_text().splitlines()):
        raise IntegratedRunError("results hash inventory count changed before publication")
    if verify_hash_manifest(scratch_teste) != audit["files_hashed"]:
        raise IntegratedRunError("audit package hash inventory count changed before publication")

    record, markdown = final_stage_record(execution, fault_results, audit)
    stage_json_tmp: Path | None = None
    stage_md_tmp: Path | None = None
    try:
        observe_filesystem("publish results directory", results,
                           lambda: os.replace(scratch_results, results))
        PUBLISHED_FINAL_PATHS.append(results)
        observe_filesystem("publish audit package directory", teste,
                           lambda: os.replace(scratch_teste, teste))
        PUBLISHED_FINAL_PATHS.append(teste)
        result_count = verify_hash_manifest(results)
        audit_count = verify_hash_manifest(teste)
        if result_count != audit["results_files_hashed"] or audit_count != audit["files_hashed"]:
            raise IntegratedRunError("published result/audit inventory differs from verified temporary packages")

        stages.mkdir(parents=True, exist_ok=True)
        json_fd, json_name = tempfile.mkstemp(prefix=".12-final-success-", suffix=".json", dir=stages)
        os.close(json_fd)
        stage_json_tmp = Path(json_name)
        FINALIZATION_TEMP_PATHS.append(stage_json_tmp)
        md_fd, md_name = tempfile.mkstemp(prefix=".12-final-success-", suffix=".md", dir=stages)
        os.close(md_fd)
        stage_md_tmp = Path(md_name)
        FINALIZATION_TEMP_PATHS.append(stage_md_tmp)
        stage_json_tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        stage_md_tmp.write_text(markdown)

        # No operation that can fail is allowed after the JSON SUCCESS marker.
        remove_temporary_tree(scratch)
        observe_filesystem("publish stage SUCCESS markdown", stage_md,
                           lambda: os.replace(stage_md_tmp, stage_md))
        PUBLISHED_FINAL_PATHS.append(stage_md)
        observe_filesystem("publish stage SUCCESS JSON", stage_json,
                           lambda: os.replace(stage_json_tmp, stage_json))
        return {"status": "PASS", "results": str(results), "teste": str(teste),
                "results_hash_entries": result_count, "teste_hash_entries": audit_count,
                "stage_json": str(stage_json)}
    except BaseException as exc:
        global LAST_FINALIZATION_FAILURE
        LAST_FINALIZATION_FAILURE = {
            "exception_type": type(exc).__name__, "exception_repr": repr(exc),
            "errno": getattr(exc, "errno", None), "filename": getattr(exc, "filename", None),
            "filename2": getattr(exc, "filename2", None), "traceback": traceback.format_exc(),
            "cwd": os.getcwd(), "events": list(FINALIZATION_EVENTS or []),
            "published_paths": [str(path) for path in PUBLISHED_FINAL_PATHS],
        }
        raise


def _run_llm_command(protocol_path: Path, command: str, env: dict[str, str],
                     *arguments: str) -> dict[str, Any]:
    progress(f"LLM: iniciando etapa `{command}`.")
    result = run([sys.executable, "-m", "scripts.experiment.llm.runner",
                  "--protocol", str(protocol_path), command, *arguments],
                 env=env, check=False, progress_label="LLM")
    try:
        payload = json_output(result, f"LLM runner {command}")
    except IntegratedRunError as exc:
        raise IntegratedRunError(
            f"LLM runner {command} returned no structured status; "
            f"exit={result.returncode}; stdout={result.stdout[-2000:]!r}; stderr={result.stderr[-2000:]!r}"
        ) from exc
    expected_events = {
        "preflight": "CREDENTIAL_PREFLIGHT_PASS",
        "freeze-plan": "EXECUTION_PLAN_FROZEN",
        "control-smoke": "CONTROL_SMOKE_COMPLETE",
        "run": "PILOT_COMPLETE",
    }
    if result.returncode or payload.get("event") != expected_events.get(command):
        raise IntegratedRunError(f"LLM runner {command} failed: {payload}")
    if command == "control-smoke" and payload.get("status") != "COMPLETED":
        raise IntegratedRunError(f"LLM control smoke did not complete: {payload}")
    if command == "run" and payload.get("transport_failed") != 0:
        raise IntegratedRunError(f"LLM runner reported transport failure: {payload}")
    progress(f"LLM: etapa `{command}` concluída ({payload.get('event')}).")
    return payload


def _export_llm_responses(temporary_run: Path, staged_run: Path, protocol_path: Path) -> dict[str, Any]:
    from scripts.experiment.llm.runner import _read_json
    from scripts.experiment.llm.protocol import build_openai_rca_request

    run_manifest = _read_json(temporary_run / "run-manifest.json")
    plan = _read_json(temporary_run / "execution-plan.json")
    private = {row["opaque_case_id"]: row for row in run_manifest.get("case_map_private", [])}
    plan_cases = {row["opaque_case_id"]: row for row in plan["cases"]}
    if set(private) != set(plan_cases):
        raise IntegratedRunError("blind runner private mapping does not cover the frozen plan")
    outcomes: dict[str, Any] = {}
    for case_id, mapping in private.items():
        source_name = Path(mapping["input_path"]).name
        if not re.fullmatch(r"F[1-5]-R[0-9]{2,}-[AB]\.json", source_name, re.ASCII):
            raise IntegratedRunError("frozen RCA Input does not carry the required local identity")
        case_dir = temporary_run / "cases" / case_id
        request_meta = json.loads((case_dir / "request-metadata.json").read_text(encoding="utf-8"))
        if request_meta.get("status") == "TRANSPORT_FAILED":
            raise IntegratedRunError(f"transport exhausted for {source_name}; run cannot be published")
        source_input = ROOT / mapping["input_path"]
        model_input = json.loads(source_input.read_text(encoding="utf-8"))
        expected_request = json.dumps(build_openai_rca_request(model_input), ensure_ascii=False,
                                      sort_keys=True, indent=2, allow_nan=False) + "\n"
        archived_request = staged_run / "llm" / "inputs" / source_name
        if not archived_request.is_file() or archived_request.read_text(encoding="utf-8") != expected_request:
            raise IntegratedRunError(f"published model-visible request differs from SDK payload for {source_name}")
        response_meta_path = case_dir / "response-metadata.json"
        response_meta = json.loads(response_meta_path.read_text(encoding="utf-8")) if response_meta_path.is_file() else None
        validation_path = case_dir / "validation.json"
        validation = json.loads(validation_path.read_text(encoding="utf-8")) if validation_path.is_file() else {"status": "NOT_AVAILABLE"}
        prediction_path = case_dir / "prediction.json"
        raw_output_path = case_dir / "raw-output.txt"
        response = {
            "response_id": (response_meta or {}).get("response_id"),
            "status": request_meta["status"],
            "requested_model": (response_meta or {}).get("requested_model"),
            "returned_model": (response_meta or {}).get("returned_model"),
            "service_tier_requested": (response_meta or {}).get("service_tier_requested"),
            "service_tier_returned": (response_meta or {}).get("service_tier_returned"),
            "api_status": (response_meta or {}).get("api_status"),
            "created_at": (response_meta or {}).get("created_at"),
            "incomplete_details": (response_meta or {}).get("incomplete_details"),
            "usage": (response_meta or {}).get("usage"),
            "estimated_cost_usd": ((response_meta or {}).get("usage") or {}).get("estimated_cost_usd"),
            "latency_ms": request_meta.get("latency_ms"),
            "latency_clean": request_meta.get("latency_clean"),
            "attempt_count": request_meta.get("attempt_count"),
            "attempts": request_meta.get("attempts", []),
            "request_fingerprint": request_meta.get("request_fingerprint"),
            "validation": {
                "structured_output": "PASS" if validation.get("status") == "PASS" else validation.get("status"),
                "semantic": "PASS" if validation.get("status") == "PASS" else validation.get("status"),
                "detail": validation,
            },
        }
        if prediction_path.is_file():
            response["prediction"] = json.loads(prediction_path.read_text(encoding="utf-8"))
        if raw_output_path.is_file():
            response["raw_model_output"] = raw_output_path.read_text(encoding="utf-8")
        target = staged_run / "llm" / "responses" / source_name
        target.write_text(json.dumps(response, ensure_ascii=False, sort_keys=True,
                                     indent=2, allow_nan=False) + "\n", encoding="utf-8")
        outcomes[source_name.removesuffix(".json")] = request_meta["status"]
    return {"outcomes": outcomes, "runner_manifest": run_manifest, "plan": plan}


def execute(output_root: Path, active_seconds: float = DEFAULT_FAULT_ACTIVE_SECONDS,
            repetitions: int = 1, purpose: str = "result_layout_end_to_end_validation",
            fault_repetitions: Mapping[str, int] | None = None,
            experiment_config: Any | None = None,
            runtime_metadata: Mapping[str, Any] | None = None,
            post_collection_cleanup: Callable[[], Mapping[str, Any]] | None = None,
            lifecycle_state: dict[str, Any] | None = None,
            resume_checkpoint_path: Path | None = None) -> dict[str, Any]:
    global FINALIZATION_EVENTS, LAST_FINALIZATION_FAILURE, FINALIZATION_SCRATCH
    global PUBLISHED_FINAL_PATHS, FINALIZATION_TEMP_PATHS
    from scripts.experiment.llm import protocol as llm_protocol
    from scripts.experiment.llm.protocol import build_openai_rca_request, verify_protocol_artifacts
    from scripts.experiment.llm.accounting import load_pricing

    from scripts.experiment.result_layout import repetition_plan
    selected_plan = repetition_plan(fault_repetitions if fault_repetitions is not None else repetitions)
    if not math.isfinite(active_seconds) or active_seconds < MIN_FAULT_ACTIVE_SECONDS:
        raise IntegratedRunError(
            f"active fault duration must be finite and at least {MIN_FAULT_ACTIVE_SECONDS:g} seconds"
        )
    physical_count = sum(selected_plan.values())
    case_count = physical_count * 2
    rca_enabled = experiment_config.rca.enabled if experiment_config is not None else True
    evaluation_enabled = experiment_config.evaluation_enabled if experiment_config is not None else True
    FINALIZATION_EVENTS = []
    LAST_FINALIZATION_FAILURE = None
    FINALIZATION_SCRATCH = None
    PUBLISHED_FINAL_PATHS = []
    FINALIZATION_TEMP_PATHS = []
    branch, collection_code_commit, status = git_state()
    if status.strip():
        raise IntegratedRunError(f"working tree must be clean before battery:\n{status}")
    if output_root.resolve() != (EXPERIMENT / "results").resolve():
        raise IntegratedRunError(f"run publication root must be {EXPERIMENT / 'results'}")
    envvars = load_env_file(VERSIONS)
    if rca_enabled and experiment_config is None:
        from scripts.experiment.llm.credentials import require_openai_credential
        require_openai_credential(ROOT)
    env = os.environ.copy()
    env.setdefault("KIND_BIN", "kind")
    env.setdefault("KUBECTL_BIN", "kubectl")
    backend = env.get("EXPERIMENT_BACKEND", "kind")
    resume_checkpoint = load_checkpoint(resume_checkpoint_path) if resume_checkpoint_path else None
    physical_commit = (resume_checkpoint.tested_commit
                       if resume_checkpoint is not None else collection_code_commit)
    checkpoint_configuration = (experiment_config.manifest_configuration()
                                if experiment_config is not None else
                                {"fault_repetitions": selected_plan})
    if resume_checkpoint is None:
        run_id = next_run_id(output_root)
        fault_order_seed = secrets.token_hex(16)
        planned_instances = shuffled_instance_ids(selected_plan, fault_order_seed)
    else:
        run_id = resume_checkpoint.run_id
        validate_resume(
            resume_checkpoint, run_id=run_id, tested_commit=collection_code_commit,
            configuration=checkpoint_configuration, active_seconds=active_seconds,
            backend=os.environ.get("EXPERIMENT_BACKEND", "kind"),
        )
        fault_order_seed = resume_checkpoint.fault_order_seed
        planned_instances = list(resume_checkpoint.planned_instances)
        if planned_instances != shuffled_instance_ids(selected_plan, fault_order_seed):
            raise IntegratedRunError("saved physical execution plan does not match resolved repetitions")
    progress(f"Run {run_id}: pipeline iniciado; {physical_count} instâncias físicas, "
             f"{case_count} casos A/B; ordem embaralhada congelada antes de F1 "
             f"(algoritmo={FAULT_ORDER_ALGORITHM}, seed={fault_order_seed}): "
             f"{', '.join(planned_instances)}.")
    run_store = ROOT / "artifacts/experiment"
    run_store.mkdir(parents=True, exist_ok=True)
    staging_run = run_store / f".{run_id}-staging"
    if staging_run.exists():
        raise IntegratedRunError(f"staging path already exists: {staging_run}")
    FINALIZATION_SCRATCH = staging_run
    input_root = run_store / f".{run_id}-private-inputs"
    temporary_llm = run_store / f".{run_id}-llm"
    temporary_protocol = run_store / f".{run_id}-protocol.json"
    plan_path = run_store / f".{run_id}-execution-plan.json"
    control_root = run_store / f".{run_id}-control-smoke"
    input_hash_path = run_store / f".{run_id}-rca-inputs.sha256"
    recovery_path = run_store / f".{run_id}-recovery"
    stale_paths = (staging_run, temporary_llm, temporary_protocol,
                   plan_path, control_root, input_hash_path)
    if resume_checkpoint is None:
        stale_paths = (*stale_paths, input_root)
    elif not input_root.is_dir():
        raise IntegratedRunError("preserved RCA Inputs are missing; refusing physical run resume")
    if any(path.exists() or path.is_symlink() for path in stale_paths):
        raise IntegratedRunError("temporary paths for the next run ID already exist; refusing reuse")
    if resume_checkpoint is None:
        if recovery_path.exists() or recovery_path.is_symlink():
            raise IntegratedRunError(f"recovery path already exists; use explicit resume or cleanup: {recovery_path}")
        checkpoint = RunCheckpoint(
            run_id=run_id, tested_commit=physical_commit, configuration=checkpoint_configuration,
            active_seconds=active_seconds, planned_instances=list(planned_instances),
            backend=backend, runtime=dict(runtime_metadata or {}),
            fault_order_seed=fault_order_seed,
        )
    else:
        if not recovery_path.is_dir() or recovery_path.is_symlink():
            raise IntegratedRunError(f"preserved recovery directory is missing or unsafe: {recovery_path}")
        checkpoint = resume_checkpoint
        checkpoint.runtime = dict(runtime_metadata or checkpoint.runtime)
    resume_stage = checkpoint.stage if resume_checkpoint is not None else ""
    with PreserveWorkOnError(recovery_path, resume=resume_checkpoint is not None) as work:
        work.mkdir(exist_ok=True)

        def save_progress(stage: str, *, current_instance: str | None = None,
                          physical_fault_started: bool | None = None,
                          raw_complete: bool | None = None,
                          completed_instances: list[str] | None = None,
                          timestamps: Mapping[str, str] | None = None) -> None:
            checkpoint.stage = stage
            checkpoint.current_instance = current_instance
            if physical_fault_started is not None:
                checkpoint.physical_fault_started = physical_fault_started
            if raw_complete is not None:
                checkpoint.raw_complete = raw_complete
            if completed_instances is not None:
                checkpoint.completed_instances = list(completed_instances)
            if timestamps:
                checkpoint.timestamps.update(timestamps)
            save_checkpoint(work / "checkpoint.json", checkpoint, now_ns=time.time_ns())
            if lifecycle_state is not None:
                lifecycle_state.clear()
                lifecycle_state.update(checkpoint.to_dict())
                lifecycle_state["recovery_path"] = str(recovery_path)

        if resume_checkpoint is None:
            save_progress("preflight")
        progress("Preflight científico: verificando working tree, provenance, PVCs, Chaos residual e serviços.")
        if checkpoint.raw_complete:
            provenance_path = work / "preflight" / "deployment-provenance.json"
            if not provenance_path.is_file():
                raise IntegratedRunError(
                    "saved deployment provenance is missing for local RAW continuation"
                )
            provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
            preflight_report = {
                "branch": branch,
                "tested_commit": physical_commit,
                "working_tree_clean": True,
                "checks": {"previous_physical_preflight": {"status": "PASS",
                                                             "reused": True}},
                "deployment_provenance": provenance,
            }
            progress("Preflight físico previamente aprovado; proveniência preservada e reutilizada.")
        else:
            preflight_report = preflight(work / "preflight", branch, physical_commit, envvars)
            progress("Preflight científico: PASS.")
        if resume_checkpoint is None:
            save_progress("normal_workload")
        if rca_enabled:
            _run_llm_command(ROOT / "scripts/experiment/llm/resources/protocol-v1.json",
                             "preflight", env)
        normal_record = work / "normal-workload.json"
        normal_raw = work / "normal-raw"
        normal_dataset = work / "normal-dataset"
        if resume_checkpoint is None:
            global_start_ns = time.time_ns()
            start_time = datetime_from_epoch_ns(global_start_ns)
            checkpoint.global_start_epoch_ns = global_start_ns
            save_progress("normal_workload", timestamps={"global_start": time_text(start_time)})
            progress("Workload normal: executando warm-up, carga medida e readiness das métricas.")
            normal_summary = run_normal_baseline(envvars, env, normal_record)
            progress("Workload normal: PASS.")
            normal_start = normal_summary["measurement_started_at"]
            normal_end = time_text(parse_time(normal_summary["finished_at"]))
            collect(normal_raw, normal_start, normal_end, normal_record,
                    physical_commit, collection_code_commit, envvars, env)
            build_dataset(normal_raw, normal_dataset, env)
        else:
            if checkpoint.global_start_epoch_ns is None:
                raise IntegratedRunError("recovery checkpoint has no exact global start timestamp")
            global_start_ns = checkpoint.global_start_epoch_ns
            start_time = datetime_from_epoch_ns(global_start_ns)
            verify_bundle(normal_raw)
            normal_summary = json.loads(normal_record.read_text(encoding="utf-8"))
        normal_end = time_text(parse_time(normal_summary["finished_at"]))
        normal_facts = {side: facts_from(normal_dataset / f"dataset-{side}.json") for side in "AB"}
        if resume_checkpoint is None:
            progress("Baseline normal: telemetria A/B construída e pronta para comparação dos faults.")
            save_progress("fault_battery_ready", timestamps={
                "global_start": time_text(start_time),
                "normal_workload_finished": normal_end,
            })

        physical_instances: dict[str, Any] = {}
        fault_results: dict[str, Any] = {}
        completed_instances: list[str] = []
        if resume_checkpoint is not None:
            completed_instances = list(checkpoint.completed_instances)
            for completed_id in completed_instances:
                instance_root = work / "instances" / completed_id
                saved = json.loads((instance_root / "instance-result.json").read_text(encoding="utf-8"))
                gt = saved["ground_truth"]
                dataset_dir = instance_root / "dataset"
                raw_bundle = instance_root / "raw"
                input_files = {side: input_root / f"{completed_id}-{side}.json" for side in "AB"}
                physical_instances[completed_id] = {
                    "ground_truth": gt, "raw_bundle": raw_bundle,
                    "datasets": {side: dataset_dir / f"dataset-{side}.json" for side in "AB"},
                    "inputs": input_files,
                }
                fault_results[completed_id] = saved["fault_result"]
            if checkpoint.stage not in {"fault_instance_complete", "semantic_validation",
                                        "collecting_global_raw", "building_global_raw_package"}:
                if not resumable_stage(checkpoint):
                    raise IntegratedRunError(
                        f"checkpoint stage {checkpoint.stage!r} is not safe to resume"
                    )
        for instance_index, identity in enumerate(planned_instances, 1):
            if identity in completed_instances:
                continue
            fault, repetition_text = identity.split("-R", 1)
            repetition = int(repetition_text)
            fault_type, location, location_kind = FAULTS[fault]
            progress(
                f"Instância {instance_index}/{physical_count} — {identity}: "
                f"fault={fault_type}; alvo={location_kind}:{location}; "
                f"duração ativa={active_seconds:g}s; iniciando execução."
            )
            fault_work = work / "instances" / identity
            fault_work.mkdir(parents=True)
            gt_path = fault_work / "ground-truth.json"
            workload_record = fault_work / "workload.json"
            raw = fault_work / "raw"
            dataset_dir = fault_work / "dataset"
            resume_current = (resume_checkpoint is not None
                              and checkpoint.current_instance == identity
                              and checkpoint.stage in {
                                  "collecting_fault_raw", "building_fault_dataset",
                                  "building_fault_input",
                              })
            if not resume_current:
                save_progress("running_fault", current_instance=identity,
                              physical_fault_started=True)
                result = run([sys.executable, "-m", "scripts.experiment.fault_smoke",
                              "--fault", fault, "--fault-id", identity,
                              "--record", str(gt_path), "--active-seconds", str(active_seconds)],
                             env=env, check=False, progress_label=identity)
                _write_json(fault_work / "fault-smoke-process.json", {
                    "exit_code": result.returncode,
                    "stdout": redact_diagnostic_text(result.stdout, env)[-20000:],
                    "stderr": redact_diagnostic_text(result.stderr, env)[-20000:],
                })
                try:
                    report = json_output(result, f"{identity} fault smoke")
                except IntegratedRunError as exc:
                    raise IntegratedRunError(
                        f"{identity} fault smoke did not return JSON (exit={result.returncode}); "
                        f"stdout={result.stdout[-2000:]!r}; stderr={result.stderr[-4000:]!r}"
                    ) from exc
                safe_report = json.loads(redact_diagnostic_text(
                    json.dumps(report, ensure_ascii=False), env
                ))
                _write_json(fault_work / "fault-smoke.json", safe_report)
                if result.returncode or report.get("status") != "PASS":
                    raise IntegratedRunError(f"{identity} injection/recovery smoke failed: {report}")
                progress(f"{identity}: fault confirmado; recuperação e remoção do Chaos passaram.")
                check_no_residual_fault_state(
                    env.get("KUBECTL_BIN", "kubectl"),
                    env.get("EXPERIMENT_KUBECTL_CONTEXT", f"kind-{envvars['KIND_CLUSTER_NAME']}"),
                    envvars["SUT_NAMESPACE"], backend,
                )
                gt = verify_gt(fault, gt_path)
                if gt.get("fault_id") != identity:
                    raise IntegratedRunError(f"{identity} Ground Truth identity mismatch")
                _write_json(workload_record, report.get("active_probe"))
                save_progress("collecting_fault_raw", current_instance=identity,
                              timestamps={f"{identity}.confirmed_start": gt["confirmed_start"],
                                          f"{identity}.confirmed_end": gt["confirmed_end"]})
            else:
                gt = verify_gt(fault, gt_path)
                report = {"active_probe": json.loads(workload_record.read_text(encoding="utf-8"))}
                progress(f"Retomada segura: {identity} já foi executada; não haverá nova injeção.")
            gt = verify_gt(fault, gt_path)
            collecting_fault = (not resume_current or checkpoint.stage == "collecting_fault_raw")
            if collecting_fault:
                if raw.exists():
                    failed_copy = fault_work / f"raw-failed-attempt-{time.time_ns()}"
                    os.replace(raw, failed_copy)
                progress(f"{identity}: coletando RAW de A/B na janela confirmada.")
                save_progress("collecting_fault_raw", current_instance=identity)
                collected = collect(raw, gt["confirmed_start"], gt["confirmed_end"],
                                    workload_record, physical_commit,
                                    collection_code_commit, envvars, env)
            else:
                verify_bundle(raw)
                collected = json.loads((raw / "manifest.json").read_text(encoding="utf-8"))
            save_progress("building_fault_dataset", current_instance=identity)
            if dataset_dir.exists():
                shutil.rmtree(dataset_dir)
            built = build_dataset(raw, dataset_dir, env)
            save_progress("building_fault_input", current_instance=identity)
            if resume_current:
                preserve_partial_outputs(
                    [input_root / f"{identity}-{side}.json" for side in "AB"]
                    + [fault_work / f"rca-input-provenance-{side}.json" for side in "AB"],
                    fault_work, identity,
                )
            inputs, facts = {}, {}
            for side in "AB":
                dataset_path = dataset_dir / f"dataset-{side}.json"
                facts[side] = facts_from(dataset_path)
                input_path = input_root / f"{identity}-{side}.json"
                input_path.parent.mkdir(parents=True, exist_ok=True)
                progress(f"{identity}-{side}: validando Dataset e gerando RCA Input.")
                inputs[side] = build_input(dataset_path, input_path,
                                           fault_work / f"rca-input-provenance-{side}.json", env)
            evidence = validate_fault_facts(fault, facts["A"], facts["B"],
                                            normal_facts["A"], normal_facts["B"])
            physical_instances[identity] = {
                "ground_truth": gt, "raw_bundle": raw,
                "datasets": {side: dataset_dir / f"dataset-{side}.json" for side in "AB"},
                "inputs": {side: Path(inputs[side]["output"]) if isinstance(inputs[side], dict)
                           and inputs[side].get("output") else input_root / f"{identity}-{side}.json"
                           for side in "AB"},
            }
            fault_results[identity] = {
                "fault": fault, "repetition": repetition, "fault_type": fault_type,
                "status": "PASS", "ground_truth": gt, "collection": collected,
                "dataset_build": built, "rca_input": inputs, "semantic_facts": evidence,
                "recovery": "PASS", "cleanup": "PASS",
            }
            _write_json(fault_work / "instance-result.json", {
                "ground_truth": gt,
                "fault_result": fault_results[identity],
            })
            completed_instances.append(identity)
            save_progress("fault_instance_complete", completed_instances=completed_instances)
            progress(f"{identity}: Ground Truth, RAW, Dataset, RCA Inputs, recovery e cleanup: PASS.")

        semantic_path = work / "semantic-validation.json"
        save_progress("semantic_validation")
        semantic_args = ["--normal-raw", str(normal_raw)]
        for fault, option in (("F4", "--f4-instance"), ("F5", "--f5-instance")):
            for repetition in range(1, selected_plan[fault] + 1):
                identity = f"{fault}-R{repetition:02d}"
                fault_dir = work / "instances" / identity
                semantic_args.extend([option, identity, str(fault_dir / "raw"),
                                      str(fault_dir / "ground-truth.json")])
        semantic_args.extend(["--output", str(semantic_path)])
        progress("Validação semântica temporal: iniciando sobre RAW normal e faults aplicáveis.")
        semantic = run_script(SEMANTIC_VALIDATOR, *semantic_args, env=env)
        if semantic.get("status") != "PASS":
            raise IntegratedRunError(f"semantic validation failed: {semantic}")
        semantic_results = semantic
        progress("Validação semântica temporal: PASS.")

        if (resume_checkpoint is not None and checkpoint.global_end_epoch_ns is not None
                and resume_stage in {"collecting_global_raw", "building_global_raw_package",
                                     "runtime_cleaned", "semantic_validation"}):
            if checkpoint.global_end_epoch_ns is None:
                raise IntegratedRunError("recovery checkpoint has no exact global end timestamp")
            global_end_ns = checkpoint.global_end_epoch_ns
        else:
            global_end_ns = time.time_ns()
        global_end = datetime_from_epoch_ns(global_end_ns)
        checkpoint.global_end_epoch_ns = global_end_ns
        control_workload = work / "run-workloads.json"
        _write_json(control_workload, {"normal": normal_summary,
                                      "faults": {key: value["semantic_facts"] for key, value in fault_results.items()}})
        global_raw = work / "global-raw"
        if checkpoint.raw_complete:
            progress("RAW global: validando bundle já coletado; nenhuma consulta ao cluster será refeita.")
            verify_bundle(global_raw)
            global_collection = json.loads((global_raw / "manifest.json").read_text(encoding="utf-8"))
            progress("RAW global preservado: integridade PASS.")
        else:
            progress("RAW global: coletando intervalo completo da execução nos tratamentos A/B.")
            save_progress("collecting_global_raw", timestamps={
                "global_end": time_text(global_end),
            })
            if global_raw.exists():
                failed_copy = work / f"global-raw-failed-attempt-{time.time_ns()}"
                os.replace(global_raw, failed_copy)
            global_collection = collect(global_raw, time_text(start_time), time_text(global_end),
                                        control_workload, physical_commit,
                                        collection_code_commit, envvars, env,
                                        start_ns=global_start_ns, end_ns=global_end_ns)
            save_progress("raw_complete", raw_complete=True)
        if post_collection_cleanup is not None:
            progress("Runtime: RAW global concluído; removendo cluster antes da fase RCA/evaluation local.")
            cleanup_record = dict(post_collection_cleanup())
            if cleanup_record.get("status") != "PASS":
                raise IntegratedRunError("post-collection runtime cleanup did not return PASS")
            runtime_metadata = dict(runtime_metadata or {})
            runtime_metadata["post_collection_cleanup"] = cleanup_record
            checkpoint.runtime = dict(runtime_metadata)
            save_progress("runtime_cleaned", raw_complete=True)
            progress("Runtime: cluster removido após coleta; RCA/evaluation continuarão localmente.")

        static_protocol_path = ROOT / "scripts/experiment/llm/resources/protocol-v1.json"
        protocol = json.loads(static_protocol_path.read_text(encoding="utf-8"))
        protocol.update({
            "input_root": str(input_root),
            "input_hash_manifest": str(run_store / f".{run_id}-rca-inputs.sha256"),
            "prompt_file": str(ROOT / "scripts/experiment/llm/resources/rca-prompt-v1.txt"),
            "schema_file": str(ROOT / "scripts/experiment/llm/resources/rca-schema-v1.json"),
            "pricing_file": str(ROOT / protocol.get(
                "pricing_file", "scripts/experiment/llm/resources/pricing-luna-default-v1.json")),
            "pilot_fault_instances": physical_count,
            "pilot_rca_inputs": case_count,
            "execution_plan_file": str(plan_path),
            "run_output_root": str(temporary_llm),
            "control_output_root": str(control_root),
            "request_archive_root": str(staging_run / "llm" / "inputs"),
        })
        if experiment_config is not None:
            from scripts.experiment.configuration import SUPPORTED_MODELS
            protocol.update({
                "model": experiment_config.rca.model,
                "reasoning_mode": experiment_config.rca.reasoning_mode,
                "reasoning_effort": experiment_config.rca.reasoning_effort,
                "max_output_tokens": experiment_config.rca.max_output_tokens,
                "service_tier": experiment_config.rca.service_tier,
                "pricing_file": SUPPORTED_MODELS[experiment_config.rca.model],
            })
        temporary_protocol.write_text(json.dumps(protocol, ensure_ascii=False, sort_keys=True,
                                                 indent=2) + "\n", encoding="utf-8")
        try:
            llm_protocol.configure_protocol(temporary_protocol)
            verify_protocol_artifacts()
            pricing = load_pricing()
            input_paths = sorted(input_root.glob("F[1-5]-R*-?.json"))
            if len(input_paths) != case_count:
                raise IntegratedRunError("current physical run did not produce the complete RCA Input set")
            progress(f"RCA Inputs: {len(input_paths)}/{case_count} encontrados; preparando árvore temporária da run.")
            create_run_tree(
                staging_run, run_id, selected_plan, physical_instances, global_raw,
                {"purpose": purpose, "git_commit": physical_commit,
                 "collection_code_commit": (collection_code_commit
                                            if collection_code_commit != physical_commit else None),
                 "fault_active_seconds": active_seconds,
                 "fault_execution_order": planned_instances,
                 "fault_execution_order_algorithm": FAULT_ORDER_ALGORITHM,
                 "fault_execution_order_seed": fault_order_seed,
                 **({"configuration": experiment_config.manifest_configuration()}
                    if experiment_config is not None else {}),
                 **({"runtime": dict(runtime_metadata)} if runtime_metadata else {}),
                 "started_at": time_text(start_time), "finished_at": time_text(global_end),
                 "experiment_interval_ns": {"start": str(global_start_ns), "end": str(global_end_ns)},
                 "workload_configuration": normal_summary.get("configuration"),
                 "deployment_provenance": preflight_report["deployment_provenance"],
                 "raw_collection": {"status": global_collection.get("status"),
                                    "window": global_collection.get("window"),
                                    "native_manifest_sha256": hashlib.sha256((global_raw / "manifest.json").read_bytes()).hexdigest(),
                                    "native_hashes_sha256": hashlib.sha256((global_raw / "hashes.sha256").read_bytes()).hexdigest()},
                 "semantic_validation": {"status": "PASS", "repetitions": semantic_results},
                 "llm": {"provider": protocol["provider"], "model": protocol["model"],
                         "protocol_version": protocol["protocol_version"],
                         "prompt_version": protocol["prompt_version"],
                         "prompt_sha256": protocol["prompt_sha256"],
                         "schema_version": protocol["schema_version"],
                         "schema_sha256": protocol["schema_sha256"],
                         "reasoning_mode": protocol["reasoning_mode"],
                         "reasoning_effort": protocol["reasoning_effort"],
                         "service_tier": protocol["service_tier"],
                         "max_output_tokens": protocol["max_output_tokens"],
                         "tools": protocol["tools"],
                         "pricing_snapshot": pricing,
                         "sdk_version": None,
                         "control_smoke": None,
                         "logical_diagnoses": case_count if rca_enabled else 0}},
            )
            from scripts.experiment.llm.runner import _git_head as _runner_commit
            llm_protocol.configure_protocol(temporary_protocol)
            for input_path in input_paths:
                raw_input = json.loads(input_path.read_text(encoding="utf-8"))
                request = build_openai_rca_request(raw_input)
                name = input_path.name
                (staging_run / "llm" / "inputs" / name).write_text(
                    json.dumps(request, ensure_ascii=False, sort_keys=True, indent=2,
                               allow_nan=False) + "\n", encoding="utf-8")
            progress("Requests model-visible arquivados; nenhuma Ground Truth ou identificação de tratamento é incluída no payload.")
            if rca_enabled:
                _run_llm_command(temporary_protocol, "preflight", env)
                frozen_plan = _run_llm_command(temporary_protocol, "freeze-plan", env)
                control = _run_llm_command(temporary_protocol, "control-smoke", env)
                pilot = _run_llm_command(temporary_protocol, "run", env,
                                         "--run-dir", str(temporary_llm))
                progress("LLM: exportando outcomes preservados para a árvore da run.")
                exported = _export_llm_responses(temporary_llm, staging_run, temporary_protocol)
                progress(f"LLM: {len(exported['outcomes'])}/{case_count} outcomes exportados sem reparo.")
                control_record = next(control_root.glob("attempt-*/control-smoke.json"), None)
                control_data = json.loads(control_record.read_text(encoding="utf-8")) if control_record else {}
            else:
                frozen_plan, control, pilot = {}, {}, {"total_transport_attempts": 0}
                exported = {"outcomes": {}, "runner_manifest": {}, "plan": {}}
                control_data = {}
            manifest_path = staging_run / "manifest.json"
            published_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            published_manifest["status"] = "FINALIZING"
            llm_block = published_manifest["llm"]
            from scripts.experiment.llm.runner import _git_head as _runner_commit
            llm_block.update({"runner_commit": _runner_commit() if rca_enabled else None,
                              "sdk_version": exported["runner_manifest"].get("openai_sdk_version"),
                              "execution_plan_sha256": frozen_plan.get("sha256"),
                              "logical_outcomes": {status: list(exported["outcomes"].values()).count(status)
                                                   for status in sorted(set(exported["outcomes"].values()))},
                              "transport_attempts": pilot.get("total_transport_attempts"),
                              "control_smoke": {"status": control.get("status"),
                                                "response_id": control_data.get("response_metadata", {}).get("response_id"),
                                                "usage": control_data.get("response_metadata", {}).get("usage"),
                                                "latency_ms": control_data.get("latency_ms"),
                                                "included_in_pilot_results": False} if rca_enabled else None})
            _write_json(manifest_path, published_manifest)
            if evaluation_enabled:
                from scripts.experiment.evaluation.evaluator import write_evaluation
                progress("Evaluator determinístico: calculando métricas e agregações A/B.")
                evaluation = write_evaluation(staging_run)
                published_manifest["llm"]["evaluation_status"] = "PASS"
                published_manifest["evaluation_status"] = "PASS"
                progress("Evaluator determinístico: PASS.")
            else:
                evaluation = {"overall": None}
                _write_json(staging_run / "evaluation" / "results.json",
                            {"status": "NOT_RUN", "reason": "EVALUATION_DISABLED"})
            published_manifest["finished_at"] = time_text(utc_now())
            published_manifest["status"] = "SUCCESS"
            _write_json(manifest_path, published_manifest)
            remove_temporary_tree(input_root)
            for temporary in (temporary_llm, control_root, plan_path,
                              input_hash_path, temporary_protocol):
                if temporary.is_dir():
                    shutil.rmtree(temporary)
                elif temporary.exists():
                    temporary.unlink()
            from scripts.experiment.llm.runner import assert_no_secret_in_artifacts
            progress("Finalização: verificando segredo, inventário de hashes e layout publicado.")
            assert_no_secret_in_artifacts([staging_run])
            outer_hashes(staging_run)
            integrity = verify_run(staging_run, selected_plan)
            destination = publish_atomic(staging_run, output_root, run_id)
            FINALIZATION_SCRATCH = None
            progress(f"Finalização: PASS; {run_id} publicado em {destination}.")
            return {"status": "PASS", "run_id": run_id,
                    "tested_commit": physical_commit,
                    "collection_code_commit": (collection_code_commit
                                                if collection_code_commit != physical_commit else None),
                    "repetitions_per_fault": (next(iter({selected_plan[f] for f in FAULTS
                                                          if selected_plan[f] > 0}))
                                                if len({selected_plan[f] for f in FAULTS
                                                        if selected_plan[f] > 0}) == 1 else None),
                    "fault_repetitions": selected_plan,
                    "physical_fault_instances": physical_count,
                    "rca_inputs": case_count, "result_path": str(destination),
                    "semantic_validation": semantic_results,
                    "global_raw_collection": global_collection,
                    "preflight": preflight_report, "pilot": pilot,
                    "control_smoke": control, "evaluation": evaluation["overall"],
                    "integrity": integrity}
        finally:
            llm_protocol.configure_protocol(static_protocol_path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=EXPERIMENT / "results")
    parser.add_argument("--active-seconds", type=float, default=DEFAULT_FAULT_ACTIVE_SECONDS)
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--purpose", default="result_layout_end_to_end_validation")
    args = parser.parse_args()
    if not math.isfinite(args.active_seconds) or args.active_seconds < MIN_FAULT_ACTIVE_SECONDS:
        parser.error(f"active-seconds must be finite and at least {MIN_FAULT_ACTIVE_SECONDS:g} seconds")
    try:
        result = execute(args.output_dir.resolve(), args.active_seconds, args.repetitions, args.purpose)
    except (IntegratedRunError, ResultLayoutError, OSError, ValueError, KeyError,
            subprocess.SubprocessError) as exc:
        reports = ROOT / "artifacts/experiment/diagnostics"
        reports.mkdir(parents=True, exist_ok=True)
        report_path = reports / f"{time.time_ns()}-failure.json"
        report = {
            "status": "FAILED", "exception_type": type(exc).__name__,
            "exception_repr": repr(exc), "errno": getattr(exc, "errno", None),
            "filename": getattr(exc, "filename", None), "filename2": getattr(exc, "filename2", None),
            "traceback": traceback.format_exc(), "cwd": os.getcwd(),
            "events": list(FINALIZATION_EVENTS or []),
            "last_finalization_failure": LAST_FINALIZATION_FAILURE,
            "published_paths": [str(path) for path in PUBLISHED_FINAL_PATHS],
        }
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        for path in (FINALIZATION_SCRATCH,):
            if path and path.exists():
                try:
                    remove_temporary_tree(path)
                except Exception:
                    pass
        print(json.dumps({"status": "FAIL", "error_type": type(exc).__name__,
                          "diagnostic": str(report_path)}, sort_keys=True))
        return 2
    print(json.dumps({"status": "PASS", "run_id": result["run_id"],
                      "repetitions_per_fault": result["repetitions_per_fault"],
                      "physical_fault_instances": result["physical_fault_instances"],
                      "rca_inputs": result["rca_inputs"],
                      "result_path": result["result_path"]}, sort_keys=True))
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
