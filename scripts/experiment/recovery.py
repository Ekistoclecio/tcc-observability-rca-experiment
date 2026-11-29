"""Durable run checkpoints and stage-aware runtime retention policy."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping


CHECKPOINT_VERSION = 1
RUN_ID_PATTERN = re.compile(r"run-[0-9]{3,}")


class RecoveryError(RuntimeError):
    """A checkpoint is unsafe, inconsistent, or cannot be resumed."""


@dataclass
class RunCheckpoint:
    run_id: str
    tested_commit: str
    configuration: dict[str, Any]
    active_seconds: float
    planned_instances: list[str]
    backend: str
    runtime: dict[str, Any]
    stage: str = "initializing"
    current_instance: str | None = None
    physical_fault_started: bool = False
    raw_complete: bool = False
    completed_instances: list[str] = field(default_factory=list)
    timestamps: dict[str, str] = field(default_factory=dict)
    global_start_epoch_ns: int | None = None
    global_end_epoch_ns: int | None = None
    fault_order_seed: str = ""
    updated_at_epoch_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_version": CHECKPOINT_VERSION,
            "run_id": self.run_id,
            "tested_commit": self.tested_commit,
            "configuration": self.configuration,
            "active_seconds": self.active_seconds,
            "planned_instances": self.planned_instances,
            "backend": self.backend,
            "runtime": self.runtime,
            "stage": self.stage,
            "current_instance": self.current_instance,
            "physical_fault_started": self.physical_fault_started,
            "raw_complete": self.raw_complete,
            "completed_instances": self.completed_instances,
            "timestamps": self.timestamps,
            "global_start_epoch_ns": self.global_start_epoch_ns,
            "global_end_epoch_ns": self.global_end_epoch_ns,
            "fault_order_seed": self.fault_order_seed,
            "updated_at_epoch_ns": self.updated_at_epoch_ns,
        }


def save_checkpoint(path: Path, checkpoint: RunCheckpoint, *, now_ns: int) -> None:
    """Atomically persist a checkpoint without exposing a partial JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.updated_at_epoch_ns = now_ns
    payload = json.dumps(checkpoint.to_dict(), ensure_ascii=False,
                         sort_keys=True, indent=2, allow_nan=False) + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                          dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def load_checkpoint(path: Path) -> RunCheckpoint:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecoveryError(f"cannot read run checkpoint {path.name}: {type(exc).__name__}") from None
    if data.get("checkpoint_version") != CHECKPOINT_VERSION:
        raise RecoveryError("unsupported run checkpoint version")
    run_id = data.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.fullmatch(run_id):
        raise RecoveryError("checkpoint contains an invalid run ID")
    required = ("tested_commit", "configuration", "planned_instances", "backend", "runtime",
                "stage", "completed_instances", "physical_fault_started", "raw_complete")
    if any(key not in data for key in required):
        raise RecoveryError("run checkpoint is missing required state")
    if not isinstance(data["planned_instances"], list) or not all(
        isinstance(item, str) for item in data["planned_instances"]
    ):
        raise RecoveryError("checkpoint has an invalid physical execution plan")
    if not isinstance(data["completed_instances"], list) or not all(
        item in data["planned_instances"] for item in data["completed_instances"]
    ):
        raise RecoveryError("checkpoint has invalid completed instance identities")
    return RunCheckpoint(
        run_id=run_id,
        tested_commit=str(data["tested_commit"]),
        configuration=dict(data["configuration"]),
        active_seconds=float(data.get("active_seconds", 0)),
        planned_instances=list(data["planned_instances"]),
        backend=str(data["backend"]),
        runtime=dict(data["runtime"]),
        stage=str(data["stage"]),
        current_instance=data.get("current_instance"),
        physical_fault_started=bool(data["physical_fault_started"]),
        raw_complete=bool(data["raw_complete"]),
        completed_instances=list(data["completed_instances"]),
        timestamps=dict(data.get("timestamps", {})),
        global_start_epoch_ns=(int(data["global_start_epoch_ns"])
                               if data.get("global_start_epoch_ns") is not None else None),
        global_end_epoch_ns=(int(data["global_end_epoch_ns"])
                             if data.get("global_end_epoch_ns") is not None else None),
        fault_order_seed=str(data.get("fault_order_seed", "")),
        updated_at_epoch_ns=int(data.get("updated_at_epoch_ns", 0)),
    )


def should_retain_runtime(checkpoint: RunCheckpoint) -> bool:
    """Keep backends only while physical work exists and complete RAW is not durable."""
    return checkpoint.physical_fault_started and not checkpoint.raw_complete


def resumable_stage(checkpoint: RunCheckpoint) -> bool:
    """Allow recovery only from deterministic, read-only collection/build stages."""
    return checkpoint.stage in {
        "collecting_fault_raw", "building_fault_dataset", "building_fault_input",
        "collecting_global_raw", "building_global_raw_package", "semantic_validation",
        "fault_instance_complete",
    }


def validate_resume(checkpoint: RunCheckpoint, *, run_id: str, tested_commit: str,
                    configuration: Mapping[str, Any], active_seconds: float,
                    backend: str) -> None:
    if checkpoint.run_id != run_id:
        raise RecoveryError("checkpoint run ID does not match requested run")
    if checkpoint.tested_commit != tested_commit:
        raise RecoveryError("resume commit differs from the original physical run")
    if checkpoint.configuration != dict(configuration):
        raise RecoveryError("resolved configuration differs from the original run")
    if checkpoint.active_seconds != active_seconds:
        raise RecoveryError("active fault duration differs from the original run")
    if checkpoint.backend != backend:
        raise RecoveryError("runtime backend differs from the original run")
    if not resumable_stage(checkpoint):
        raise RecoveryError(
            f"checkpoint stage {checkpoint.stage!r} is not safely resumable; human review required"
        )
