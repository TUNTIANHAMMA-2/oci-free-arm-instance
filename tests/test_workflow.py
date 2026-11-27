"""Exercise the real fail-closed workflow shell with a fake gh I/O boundary."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "create-vm.yml"


def disable_script():
    text = WORKFLOW.read_text(encoding="utf-8")
    marker = "      - name: Disable this workflow when stopped"
    if marker not in text:
        raise AssertionError("workflow must automatically disable itself fail-closed")
    step = text.split(marker, 1)[1].split("\n      - name:", 1)[0]
    return textwrap.dedent(step.split("        run: |\n", 1)[1])


class WorkflowTests(unittest.TestCase):
    def run_disable(self, **changes):
        with tempfile.TemporaryDirectory() as directory:
            startup = Path(directory) / "fake-gh.sh"
            calls = Path(directory) / "calls"
            startup.write_text(textwrap.dedent('''\
                gh() {
                  printf '%s\\n' "$*" >> "$CALL_LOG"
                  if [ "$2" = "--method" ]; then return "$DISABLE_RC"; fi
                  count=0
                  if [ -f "$READ_COUNT" ]; then read -r count < "$READ_COUNT"; fi
                  count=$((count + 1))
                  printf '%s\\n' "$count" > "$READ_COUNT"
                  if [ "$count" -le "$ACTIVE_READS" ]; then
                    printf '%s\\n' active
                  else
                    printf '%s\\n' "$WORKFLOW_STATE"
                  fi
                  return "$GET_RC"
                }
                sleep() { printf 'sleep %s\\n' "$*" >> "$CALL_LOG"; }
                '''), encoding="utf-8")
            env = dict(BASH_ENV=startup.as_posix(), CALL_LOG=calls.as_posix(),
                       READ_COUNT=(Path(directory) / "read-count").as_posix(),
                       GH_REPO="example/arm-retry", GH_TOKEN="fake-token",
                       DISABLE_RC="0", GET_RC="0", ACTIVE_READS="0",
                       WORKFLOW_STATE="disabled_manually")
            env.update(changes)
            process = subprocess.run([shutil.which("bash"), "-c", disable_script()], env=env,
                                     capture_output=True, text=True, check=False)
            return process, calls.read_text().splitlines()

    def test_disable_uses_own_workflow_and_verifies_readback(self):
        process, calls = self.run_disable()
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(calls, [
            "api --method PUT repos/example/arm-retry/actions/workflows/create-vm.yml/disable",
            "api repos/example/arm-retry/actions/workflows/create-vm.yml --jq .state",
        ])

    def test_disable_readback_retries_stale_active_state(self):
        process, calls = self.run_disable(ACTIVE_READS="1")
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(calls, [
            "api --method PUT repos/example/arm-retry/actions/workflows/create-vm.yml/disable",
            "api repos/example/arm-retry/actions/workflows/create-vm.yml --jq .state",
            "sleep 2",
            "api repos/example/arm-retry/actions/workflows/create-vm.yml --jq .state",
        ])

    def test_disable_readback_exhaustion_fails_with_static_reason(self):
        process, calls = self.run_disable(WORKFLOW_STATE="active")
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(process.stderr, "Workflow disable readback failed.\n")
        self.assertEqual(calls, [
            "api --method PUT repos/example/arm-retry/actions/workflows/create-vm.yml/disable",
        ] + [item for attempt in range(6) for item in (
            (["sleep 2"] if attempt else []) +
            ["api repos/example/arm-retry/actions/workflows/create-vm.yml --jq .state"]
        )])

    def test_disable_http_failures_are_not_retried_or_accepted(self):
        for changes, expected_calls in (({"DISABLE_RC": "1"}, 1), ({"GET_RC": "1"}, 2)):
            with self.subTest(changes=changes):
                process, calls = self.run_disable(**changes)
                self.assertNotEqual(process.returncode, 0)
                self.assertEqual(len(calls), expected_calls)
                self.assertFalse(any(call.startswith("sleep ") for call in calls))

    def test_workflow_contract_is_manual_only_with_safe_stop_guard(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for expected in (
            "workflow_dispatch:",
            "contents: read", "actions: write", "group: oci-arm-provision",
            "cancel-in-progress: false", "timeout-minutes: 10",
            "actions/checkout@v4", "actions/setup-python@v5",
            "python-version: '3.11'", "cache: pip", "-r requirements.txt",
            "if: ${{ always() && steps.provision.outputs.stop != 'false' }}",
            "GH_TOKEN: ${{ github.token }}", "id: provision",
            "run: python scripts/provision.py",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("cron:", text)
        self.assertNotIn("continue-on-error", text)
        self.assertNotIn("DISCORD", text)
        # GitHub expressions belong in env / conditions, never shell bodies.
        run_lines = []
        in_run = False
        for line in text.splitlines():
            if line.startswith("        run:"):
                in_run = line.endswith("|")
                run_lines.append(line)
            elif in_run and line.startswith("          "):
                run_lines.append(line)
            elif line.strip():
                in_run = False
        self.assertNotIn("${{", "\n".join(run_lines))
        self.assertEqual((ROOT / "requirements.txt").read_text().strip(), "oci==2.193.0")

    def test_summary_executes_with_fail_closed_defaults(self):
        import sys
        text = WORKFLOW.read_text(encoding="utf-8")
        block = text.split("      - name: Write sanitized summary", 1)[1].split("        run: |\n", 1)[1]
        shell = textwrap.dedent(block)
        python = shell.split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            env = {"GITHUB_STEP_SUMMARY": str(summary)}
            process = subprocess.run([sys.executable, "-c", python], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertIn("Status: `not_run`", summary.read_text())
            self.assertIn("Stop: `true`", summary.read_text())


if __name__ == "__main__":
    unittest.main()
