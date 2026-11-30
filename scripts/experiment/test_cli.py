from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.experiment import cli


class ExecutionLogTests(unittest.TestCase):
    def test_process_environment_exports_and_restores_physical_revision(self):
        key = "EXPERIMENT_EXPECTED_GIT_REVISION"
        with patch.dict("os.environ", {key: "old-revision"}, clear=False):
            with cli._process_environment({key: "physical-revision"}):
                self.assertEqual(os.environ[key], "physical-revision")
            self.assertEqual(os.environ[key], "old-revision")

    def test_setup_subprocess_is_streamed_and_persisted_with_secret_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "deploy.sh"
            script.write_text("printf 'deploy token=secret-value\\n'\n", encoding="utf-8")
            log = root / "execution.log"
            with patch.object(cli, "EXECUTION_LOG_PATH", log):
                output = io.StringIO()
                with redirect_stdout(output):
                    cli._run(script, {"OPENAI_API_KEY": "secret-value"}, "test stage")
            self.assertIn("deploy token=[REDACTED]", output.getvalue())
            self.assertIn("deploy token=[REDACTED]", log.read_text(encoding="utf-8"))
            self.assertNotIn("secret-value", log.read_text(encoding="utf-8"))

    def test_failed_setup_subprocess_keeps_output_and_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fail.sh"
            script.write_text("printf 'rollout diagnostic\\n'; exit 7\n", encoding="utf-8")
            log = root / "execution.log"
            with patch.object(cli, "EXECUTION_LOG_PATH", log):
                with self.assertRaisesRegex(subprocess.CalledProcessError, "7"):
                    cli._run(script, {}, "failing stage")
            content = log.read_text(encoding="utf-8")
            self.assertIn("rollout diagnostic", content)
            self.assertIn("exit_code=7", content)

    def test_log_directory_and_file_are_private(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "ROOT", Path(tmp)):
            path = cli._start_execution_log()
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
