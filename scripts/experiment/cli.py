"""User-facing, offline-validatable experiment entrypoint."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from dotenv import dotenv_values, load_dotenv

from scripts.experiment.configuration import (
    DEFAULT_FAULT_ACTIVE_SECONDS, ConfigurationError, ROOT, format_plan, resolve_config,
)
from scripts.experiment.llm.credentials import verify_env_git_safety
from scripts.experiment.prerequisites import (
    DependencyPreflightError, check_doks_plan_dependencies, check_git_available,
    check_runtime_dependencies,
)
from scripts.experiment.doks_runtime import DoksOptions, DoksRuntime, DoksRuntimeError


def _run(script: Path, env: dict[str, str], label: str) -> None:
    print(f"\n[{label}] Iniciando...", flush=True)
    subprocess.run(["bash", str(script)], cwd=ROOT, env=env, check=True)
    print(f"[{label}] Concluído.", flush=True)


@contextmanager
def _process_environment(environment: dict[str, str]):
    """Temporarily expose selected runtime settings to the integrated runner."""
    keys = (
        "EXPERIMENT_BACKEND", "EXPERIMENT_KUBECTL_CONTEXT", "KUBECONFIG",
        "DOCKER_CONFIG", "EXPERIMENT_KUSTOMIZE_ROOT", "EXPERIMENT_APP_KUSTOMIZE_ROOT",
        "EXPERIMENT_IMAGE_PREFIX_OVERRIDE", "DO_REGISTRY_NAME", "DO_NODE_COUNT",
        "DO_CLUSTER_NAME", "DO_REGION", "DO_KUBERNETES_VERSION", "DO_NODE_SIZE",
        "EXPERIMENT_KUBERNETES_VERSION", "DOCTL_BIN", "TERRAFORM_BIN",
        "DIGITALOCEAN_ACCESS_TOKEN", "DO_API_TOKEN", "DIGITALOCEAN_TOKEN",
        "KUBECTL_BIN", "KIND_BIN",
    )
    previous = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            if key in environment:
                os.environ[key] = environment[key]
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _active_kind_clusters(kind_bin: str, expected_version: str) -> list[str]:
    try:
        result = subprocess.run([kind_bin, "get", "clusters"], cwd=ROOT,
                                text=True, capture_output=True, check=True)
    except FileNotFoundError:
        raise ConfigurationError(
            f"Kind executable not found: {kind_bin!r}. Install the pinned Kind {expected_version} "
            "and ensure it is on PATH, or set KIND_BIN to its absolute path. "
            "See docs/experiment/README.md."
        ) from None
    return result.stdout.split()


def _require_clean_working_tree() -> None:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain"],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    if result.returncode:
        raise ConfigurationError("could not inspect Git working tree before runtime creation")
    dirty = [line for line in result.stdout.splitlines() if line.strip()]
    if dirty:
        details = "\n".join(f"- {line[3:]}" for line in dirty[:20])
        suffix = "\n- ..." if len(dirty) > 20 else ""
        raise ConfigurationError(
            "working tree must be clean before creating an experimental runtime; "
            "commit or move these files outside the repository first:\n"
            f"{details}{suffix}"
        )


def _safe_integrated_error_detail(error: Exception) -> str:
    """Expose controlled pipeline failures while redacting credential values."""
    detail = str(error)
    for key, value in os.environ.items():
        normalized = key.upper()
        if value and any(marker in normalized for marker in ("TOKEN", "API_KEY", "SECRET", "PASSWORD")):
            detail = detail.replace(value, "[REDACTED]")
    return detail


def run_experiment(env_file: Path | None = None, dry_run: bool = False,
                   active_seconds: float = DEFAULT_FAULT_ACTIVE_SECONDS,
                   backend: str = "kind", doks_region: str | None = None,
                   doks_kubernetes_version: str | None = None,
                   doks_registry: str | None = None, doks_node_count: int = 6,
                   doks_node_size: str = "c-4", plan_only: bool = False) -> int:
    selected_env = (env_file or ROOT / ".env").resolve()
    if not selected_env.is_relative_to(ROOT):
        raise ConfigurationError("configuration file must be inside the repository root")
    if not selected_env.is_file():
        raise ConfigurationError(f"repository environment file not found: {selected_env.name}; copy .env.example to .env")
    check_git_available(os.environ)
    try:
        verify_env_git_safety(ROOT)
    except Exception as exc:
        raise ConfigurationError(str(exc)) from None
    # Do not override values supplied by the invoking process.
    load_dotenv(dotenv_path=selected_env, override=False, encoding="utf-8")
    config = resolve_config(ROOT, selected_env, os.environ, active_seconds)
    doks_options = None
    if backend == "doks":
        if (not doks_region or not doks_kubernetes_version
                or (not doks_registry and not plan_only)):
            raise ConfigurationError(
                "DOKS requires --doks-region and --doks-kubernetes-version; a normal run also "
                "requires an existing --doks-registry"
            )
        try:
            doks_options = DoksOptions(
                region=doks_region, kubernetes_version=doks_kubernetes_version,
                registry_name=doks_registry, node_count=doks_node_count,
                node_size=doks_node_size,
            )
            doks_options.validate()
        except DoksRuntimeError as exc:
            raise ConfigurationError(str(exc)) from None
    elif backend != "kind":
        raise ConfigurationError("--backend must be one of: kind, doks")
    if plan_only and backend != "doks":
        raise ConfigurationError("--plan-only requires --backend doks")
    if plan_only and dry_run:
        raise ConfigurationError("--plan-only and --dry-run cannot be used together")
    print(format_plan(config), flush=True)
    if dry_run:
        if backend == "doks":
            print("\nDOKS PLAN")
            print(f"Region: {doks_options.region}")
            print(f"Kubernetes: {doks_options.kubernetes_version}")
            print(f"Node pool: {doks_options.node_count} × {doks_options.node_size} (autoscaling off)")
            print(f"Registry: {doks_options.registry_name or '(not required for dry-run)'}")
        print("\nDRY-RUN: no cluster, fault, OpenAI request, or result run created.")
        return 0

    env = os.environ.copy()
    env["EXPERIMENT_BACKEND"] = backend
    if not env.get("DIGITALOCEAN_ACCESS_TOKEN", "").strip():
        token = env.get("DO_API_TOKEN", "").strip() or env.get("DIGITALOCEAN_TOKEN", "").strip()
        if token:
            env["DIGITALOCEAN_ACCESS_TOKEN"] = token
    kind_bin = env.get("KIND_BIN", "kind")
    versions = ROOT / "config/experiment/environment/versions.env"
    pinned = dotenv_values(versions, encoding="utf-8")
    if not pinned.get("KIND_VERSION") or not pinned.get("KIND_CLUSTER_NAME"):
        raise ConfigurationError("experiment environment version manifest is missing Kind settings")
    if plan_only:
        check_doks_plan_dependencies(env, pinned)
        notes = []
    else:
        notes = check_runtime_dependencies(env, pinned, backend)
    for note in notes:
        print(f"DEPENDENCY NOTE: {note}", flush=True)
    if backend == "kind":
        clusters = _active_kind_clusters(kind_bin, pinned["KIND_VERSION"])
        if clusters:
            raise ConfigurationError(
                "exclusive Kind runtime required; remove conflicting clusters before running: "
                + ", ".join(clusters)
            )
        print("\n[Preflight] Dependências válidas; runtime Kind exclusivo confirmado.", flush=True)
    else:
        print("\n[Preflight] Dependências válidas; provisionamento DOKS dedicado confirmado.", flush=True)

    if plan_only:
        runtime = DoksRuntime(
            doks_options,
            terraform=env.get("TERRAFORM_BIN", "terraform"),
            doctl=env.get("DOCTL_BIN", "doctl"),
            kubectl=env.get("KUBECTL_BIN", "kubectl"),
            environment=env,
        )
        runtime.plan_only()
        print("\n[Preflight] Plano validado; nenhum cluster ou recurso foi criado.", flush=True)
        return 0

    _require_clean_working_tree()

    cluster_name = pinned["KIND_CLUSTER_NAME"]
    creation_started = False
    runtime_cleaned = False
    runtime: DoksRuntime | None = None
    temporary_directory: str | None = None
    runtime_metadata: dict[str, str] = {}
    try:
        if backend == "kind":
            creation_started = True
            _run(ROOT / "scripts/experiment/environment/create.sh", env, "Ambiente 1/5 — Kind")
        else:
            temporary_directory = tempfile.mkdtemp(prefix="tcc-experiment-v2-doks-")
            env["KUBECONFIG"] = str(Path(temporary_directory) / "kubeconfig")
            env["DOCKER_CONFIG"] = str(Path(temporary_directory) / "docker-config")
            Path(env["DOCKER_CONFIG"]).mkdir(mode=0o700)
            runtime = DoksRuntime(
                doks_options,
                terraform=env.get("TERRAFORM_BIN", "terraform"),
                doctl=env.get("DOCTL_BIN", "doctl"),
                kubectl=env.get("KUBECTL_BIN", "kubectl"),
                environment=env,
            )
            creation_started = True
            print("\n[DOKS] Criando cluster e pools efêmeros pelo Terraform...", flush=True)
            runtime_metadata = runtime.provision()
            runtime_metadata["backend"] = "doks"
            env.update({
                "EXPERIMENT_KUBECTL_CONTEXT": runtime.context,
                "EXPERIMENT_KUSTOMIZE_ROOT": str(ROOT / "kustomize/experiment-v2-doks"),
                "EXPERIMENT_APP_KUSTOMIZE_ROOT": str(
                    ROOT / "kustomize/experiment-v2-doks/application"
                ),
                "EXPERIMENT_IMAGE_PREFIX_OVERRIDE": (
                    f"registry.digitalocean.com/{doks_options.registry_name}/tcc-experiment-v2"
                ),
                "DO_REGISTRY_NAME": doks_options.registry_name,
                "DO_NODE_COUNT": str(doks_options.node_count),
                "DO_CLUSTER_NAME": runtime.cluster_name,
                "DO_REGION": doks_options.region,
                "DO_KUBERNETES_VERSION": doks_options.kubernetes_version,
                "DO_NODE_SIZE": doks_options.node_size,
                "EXPERIMENT_KUBERNETES_VERSION": (
                    "v" + doks_options.kubernetes_version.split("-do.", 1)[0]
                ),
            })
            print(
                f"[DOKS] Cluster Ready: {runtime.cluster_name}; "
                f"{doks_options.node_count} nodes {doks_options.node_size} em {doks_options.region}.",
                flush=True,
            )
        _run(ROOT / "scripts/experiment/environment/install-chaos-mesh.sh", env,
             "Ambiente 2/5 — Chaos Mesh")
        _run(ROOT / "scripts/experiment/environment/deploy.sh", env,
             "Ambiente 3/5 — aplicação e provenance")
        _run(ROOT / "scripts/experiment/observability-a/deploy.sh", env,
             "Ambiente 4/5 — observabilidade A")
        _run(ROOT / "scripts/experiment/observability-b/deploy.sh", env,
             "Ambiente 5/5 — observabilidade B")
        experiment_scripts = str(ROOT / "scripts/experiment")
        if experiment_scripts not in sys.path:
            sys.path.insert(0, experiment_scripts)
        from scripts.experiment.run_integrated_validation import execute

        def cleanup_after_collection() -> dict[str, str]:
            nonlocal runtime_cleaned
            if backend == "doks":
                if runtime is None:
                    raise ConfigurationError("DOKS runtime owner is unavailable during cleanup")
                print(f"\n[Limpeza] Coleta física e RAW global concluídas; removendo DOKS "
                      f"{runtime.cluster_name} antes do RCA/evaluation local...", flush=True)
                runtime.cleanup()
                runtime_cleaned = True
                print("[Limpeza] Cluster DOKS e recursos efêmeros removidos antes da inferência.",
                      flush=True)
                return {"status": "PASS", "backend": "doks",
                        "point": "after_physical_and_global_raw_collection",
                        "cluster": runtime.cluster_name, "removed_before_rca": "true"}

            print(f"\n[Limpeza] Coleta física e RAW global concluídas; removendo Kind "
                  f"{cluster_name} antes do RCA/evaluation local...", flush=True)
            current = _active_kind_clusters(kind_bin, pinned["KIND_VERSION"])
            if cluster_name in current:
                subprocess.run([kind_bin, "delete", "cluster", "--name", cluster_name],
                               cwd=ROOT, env=env, check=True)
            remaining = _active_kind_clusters(kind_bin, pinned["KIND_VERSION"])
            if cluster_name in remaining:
                raise ConfigurationError(f"owned Kind cluster remains after cleanup: {cluster_name}")
            runtime_cleaned = True
            print("[Limpeza] Cluster Kind removido antes da inferência.", flush=True)
            return {"status": "PASS", "backend": "kind",
                    "point": "after_physical_and_global_raw_collection",
                    "cluster": cluster_name, "removed_before_rca": "true"}

        with _process_environment(env):
            result = execute((ROOT / "docs/experiment/results").resolve(),
                             active_seconds=config.fault_active_seconds,
                             fault_repetitions=config.fault_repetitions,
                             purpose="configured_experiment_run", experiment_config=config,
                             runtime_metadata=runtime_metadata or {"backend": "kind"},
                             post_collection_cleanup=cleanup_after_collection)
        print(f"\n[Concluído] Run {result['run_id']} publicada em {result['result_path']}.",
              flush=True)
        print(f"[Concluído] Fault instances: {result['physical_fault_instances']}; "
              f"RCA inputs: {result['rca_inputs']}; integrity: PASS.", flush=True)
        if config.rca.enabled:
            pilot = result.get("pilot", {})
            print("[Concluído] Diagnósticos: "
                  f"{pilot.get('completed_valid', 0)} válidos, "
                  f"{pilot.get('semantic_invalid', 0)} semanticamente inválidos, "
                  f"{pilot.get('refused', 0)} recusas, "
                  f"{pilot.get('incomplete', 0)} incompletos.", flush=True)
        print(f"[Concluído] Avaliação: {'PASS' if config.evaluation_enabled else 'desabilitada'}.",
              flush=True)
        return 0
    finally:
        if creation_started and backend == "kind" and not runtime_cleaned:
            try:
                current = _active_kind_clusters(kind_bin, pinned["KIND_VERSION"])
            except (ConfigurationError, OSError, subprocess.CalledProcessError):
                current = []
            if cluster_name in current:
                print(f"\n[Limpeza] Removendo cluster experimental efêmero {cluster_name}...",
                      flush=True)
                subprocess.run([kind_bin, "delete", "cluster", "--name", cluster_name],
                               cwd=ROOT, env=env, check=False)
                print("[Limpeza] Cluster experimental removido.", flush=True)
        elif creation_started and runtime is not None and not runtime_cleaned:
            print(f"\n[Limpeza] Removendo apenas o cluster DOKS desta execução ({runtime.cluster_name})...",
                  flush=True)
            try:
                runtime.cleanup()
                print("[Limpeza] Cluster e recursos associados removidos.", flush=True)
            except DoksRuntimeError as exc:
                print(f"[Limpeza] FALHA ao remover cluster DOKS: {exc}", file=sys.stderr, flush=True)
        if temporary_directory:
            shutil.rmtree(temporary_directory, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="validate and print configuration without side effects")
    parser.add_argument("--plan-only", action="store_true",
                        help="for DOKS, authenticate and show a Terraform plan without applying it")
    parser.add_argument("--active-seconds", type=float, default=DEFAULT_FAULT_ACTIVE_SECONDS,
                        help="fault active duration, applied uniformly to enabled faults")
    parser.add_argument("--env-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--backend", choices=("kind", "doks"), default="kind",
                        help="cluster backend; default: local Kind")
    parser.add_argument("--doks-region", help="DigitalOcean region slug, required for DOKS")
    parser.add_argument("--doks-kubernetes-version",
                        help="pinned DOKS Kubernetes version, for example 1.35.1-do.0")
    parser.add_argument("--doks-registry", help="existing DigitalOcean Container Registry name")
    parser.add_argument("--doks-node-count", type=int, default=6,
                        help="fixed worker count for DOKS; default: 6")
    parser.add_argument("--doks-node-size", default="c-4",
                        help="DOKS CPU-Optimized 4 vCPU/8 GiB size slug; default: c-4")
    args = parser.parse_args(argv)
    try:
        return run_experiment(
            args.env_file, args.dry_run, args.active_seconds, args.backend,
            args.doks_region, args.doks_kubernetes_version, args.doks_registry,
            args.doks_node_count, args.doks_node_size, args.plan_only,
        )
    except ConfigurationError as exc:
        print(f"CONFIGURATION ERROR: {exc}", file=sys.stderr)
        return 2
    except DependencyPreflightError as exc:
        print(f"DEPENDENCY PREFLIGHT FAILED:\n{exc}", file=sys.stderr)
        return 2
    except DoksRuntimeError as exc:
        print(f"DOKS PREFLIGHT/PROVISIONING FAILED: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"EXPERIMENT FAILED: setup or integrated runner exited {exc.returncode}", file=sys.stderr)
        return exc.returncode or 1
    except Exception as exc:
        # Unknown exception text is not trusted for terminal output: SDK or
        # transport exceptions must never echo credential material.
        detail = ""
        if type(exc).__name__ == "IntegratedRunError":
            detail = f": {_safe_integrated_error_detail(exc)}"
        print(f"EXPERIMENT FAILED: {type(exc).__name__}{detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
