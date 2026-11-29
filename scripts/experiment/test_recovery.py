from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from scripts.experiment.recovery import (
    RecoveryError,
    RunCheckpoint,
    load_checkpoint,
    resumable_stage,
    save_checkpoint,
    should_retain_runtime,
    validate_resume,
)


class RecoveryCheckpointTests(unittest.TestCase):
    def checkpoint(self, **overrides):
        fields = {
            "run_id": "run-006",
            "tested_commit": "a" * 40,
            "configuration": {"faults": {"F1": 1}, "rca": {"enabled": True}},
            "active_seconds": 60.0,
            "planned_instances": ["F1-R01"],
            "backend": "doks",
            "runtime": {"cluster": "tcc-experiment-v2-12345678"},
            "stage": "collecting_fault_raw",
            "current_instance": "F1-R01",
            "physical_fault_started": True,
            "raw_complete": False,
            "completed_instances": [],
            "timestamps": {"confirmed_start": "2026-11-29T12:00:00Z"},
        }
        fields.update(overrides)
        return RunCheckpoint(**fields)

    def test_checkpoint_round_trip_is_atomic_json_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run-checkpoint.json"
            checkpoint = self.checkpoint()
            save_checkpoint(path, checkpoint, now_ns=123)
            loaded = load_checkpoint(path)
            self.assertEqual(loaded.to_dict(), checkpoint.to_dict())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_retain_runtime_after_fault_before_verified_raw(self):
        self.assertTrue(should_retain_runtime(self.checkpoint()))

    def test_cleanup_runtime_before_fault_or_after_global_raw(self):
        self.assertFalse(should_retain_runtime(self.checkpoint(physical_fault_started=False)))
        self.assertFalse(should_retain_runtime(self.checkpoint(raw_complete=True)))

    def test_only_read_only_collection_and_build_stages_are_resumable(self):
        self.assertTrue(resumable_stage(self.checkpoint(stage="collecting_global_raw")))
        self.assertTrue(resumable_stage(self.checkpoint(stage="building_fault_dataset")))
        self.assertFalse(resumable_stage(self.checkpoint(stage="running_fault")))
        self.assertFalse(resumable_stage(self.checkpoint(stage="running_llm")))

    def test_resume_requires_same_commit_configuration_duration_and_backend(self):
        checkpoint = self.checkpoint()
        validate_resume(checkpoint, run_id="run-006", tested_commit="a" * 40,
                        configuration=checkpoint.configuration, active_seconds=60.0,
                        backend="doks")
        for change, expected in (
            ({"tested_commit": "b" * 40}, "commit differs"),
            ({"backend": "kind"}, "backend differs"),
            ({"active_seconds": 30.0}, "duration differs"),
            ({"configuration": {"faults": {"F1": 2}}}, "configuration differs"),
        ):
            changed = self.checkpoint(**change)
            with self.assertRaisesRegex(RecoveryError, expected):
                validate_resume(changed, run_id="run-006", tested_commit="a" * 40,
                                configuration=checkpoint.configuration, active_seconds=60.0,
                                backend="doks")

    def test_invalid_checkpoint_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checkpoint.json"
            path.write_text(json.dumps({"checkpoint_version": 99}), encoding="utf-8")
            with self.assertRaisesRegex(RecoveryError, "unsupported"):
                load_checkpoint(path)


if __name__ == "__main__":
    unittest.main()
