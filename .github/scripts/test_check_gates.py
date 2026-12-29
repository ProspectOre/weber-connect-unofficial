"""Fail if CI stops running scripts/check.sh, or check.sh stops running a gate.

CI runs this on its own in the matrix job and check.sh runs it again, so
removing either one is caught by the other. Standard library only.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYTEST = (
    "pytest -q --asyncio-mode=auto tests_native --cov=custom_components/weber_connect"
    " --cov-branch --cov-report=term-missing --cov-fail-under=100"
    " [debug=1 warnings=error::RuntimeWarning]"
)
GATES = (
    "python3 .github/scripts/agent-text-check.py .",
    "python3 .github/scripts/delivery-contract.py .",
    "python3 -B -m unittest discover -s .github/scripts -p test_*.py",
    "ruff check custom_components tests_native scripts",
    "ruff format --check custom_components tests_native scripts",
    "mypy --python-version 3.14 --strict --ignore-missing-imports custom_components/weber_connect",
    "bandit -q -r custom_components/weber_connect scripts",
    PYTEST,
    "python3 scripts/validate_release.py",
    "python3 scripts/support.py validate",
    "python3 scripts/support.py render --check",
    "pip-audit --requirement requirements-runtime.txt --no-deps --disable-pip",
)
# Each tool is replaced by this: it logs its command line and fails on request.
STUB = """#!/bin/sh
call="${0##*/} $*"
[ "${0##*/}" = pytest ] && call="$call [debug=$PYTHONASYNCIODEBUG warnings=$PYTHONWARNINGS]"
echo "$call" >> "$CALLS"
[ "$call" != "$FAIL" ]
"""
# Whole steps each job must hold, with action pins replaced by `PIN`. An added
# `if:` or `continue-on-error:`, or a changed command, no longer matches.
STEPS = {
    "matrix": (
        "- name: Check that no CI gate was dropped\n"
        "        run: python3 -B -m unittest discover -s .github/scripts -p test_check_gates.py",
        "- id: resolve\n"
        "        run: python3 scripts/ha_compatibility.py matrix --lanes minimum,stable"
        ' >> "$GITHUB_OUTPUT"',
    ),
    "validate": (
        "- name: Run every check\n        run: bash scripts/check.sh",
        "- if: matrix.lane == 'minimum'\n"
        "        name: Lint workflows\n"
        "        env:\n"
        "          GOBIN: ${{ runner.temp }}/bin\n"
        "        run: |\n"
        "          go install github.com/rhysd/actionlint/cmd/actionlint@PIN\n"
        '          "$GOBIN/actionlint"',
    ),
    "attribution": (
        "- name: Check for AI attribution\n        run: python3 .github/scripts/attribution.py",
    ),
    "hassfest": ("- uses: home-assistant/actions/hassfest@PIN",),
    "hacs": ("- uses: hacs/action@PIN\n        with:\n          category: integration",),
    "codeql": (
        "- uses: github/codeql-action/init@PIN\n        with:\n          languages: python",
        "- uses: github/codeql-action/analyze@PIN\n"
        "        with:\n"
        "          category: /language:python\n"
        "          upload: ${{ github.event_name != 'pull_request'"
        " || github.event.pull_request.head.repo.full_name == github.repository }}",
    ),
}
# The steps that decide the required check, whole, so an early exit is a change.
STEPS["ci"] = (
    """\
- name: Require every release gate
        if: ${{ !fromJSON(env.RECHECK) }}
        env:
          ATTRIBUTION: ${{ needs.attribution.result }}
          MATRIX: ${{ needs.matrix.result }}
          VALIDATE: ${{ needs.validate.result }}
          HASSFEST: ${{ needs.hassfest.result }}
          HACS: ${{ needs.hacs.result }}
          CODEQL: ${{ needs.codeql.result }}
          EVENT: ${{ github.event_name }}
        run: |
          echo "attribution: $ATTRIBUTION"
          echo "matrix resolution: $MATRIX"
          echo "native integration matrix: $VALIDATE"
          echo "hassfest: $HASSFEST"
          echo "hacs: $HACS"
          echo "codeql: $CODEQL"
          if [ "$EVENT" = pull_request ]; then test "$ATTRIBUTION" = success; fi
          test "$MATRIX" = success
          test "$VALIDATE" = success
          test "$HASSFEST" = success
          test "$HACS" = success
          test "$CODEQL" = success""",
    """\
- name: Require attribution and the last code run for this head
        if: ${{ fromJSON(env.RECHECK) }}
        env:
          ATTRIBUTION: ${{ needs.attribution.result }}
          GH_TOKEN: ${{ github.token }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
        run: |
          test "$ATTRIBUTION" = success
          .github/scripts/last-code-run.sh ci""",
)


def ci_errors(workflow):
    """Return what the workflow no longer runs unconditionally."""
    workflow = re.sub(r"@[0-9a-f]{40}\b", "@PIN", workflow)
    parts = re.split(r"^  ([\w-]+):\n", workflow[workflow.index("\njobs:\n") :], flags=re.M)
    jobs = dict(zip(parts[1::2], parts[2::2], strict=True))
    errors = []
    for name, steps in STEPS.items():
        found = [
            re.sub(r"^ *#.*\n?", "", step, flags=re.M).strip()
            for step in re.split(r"^      (?=- )", jobs.get(name, ""), flags=re.M)
        ]
        errors += [f"{name}: missing or changed: {step}" for step in steps if step not in found]
    if "\n    if: always()\n" not in jobs.get("ci", ""):
        errors.append("ci: must run after a failed or skipped job")
    if re.search(r"^    if:", jobs.get("validate", ""), re.M):
        errors.append("validate: must not be conditional")
    if "continue-on-error" in workflow:
        errors.append("continue-on-error hides a failed gate")
    return errors


def run_check(script, fail=""):
    """Run check.sh with every tool stubbed; return its result and the calls."""
    with tempfile.TemporaryDirectory() as root:
        base = Path(root)
        (base / "scripts").mkdir()
        (base / "scripts/check.sh").write_text(script)
        (base / "bin").mkdir()
        for tool in ("python3", "git", "ruff", "mypy", "bandit", "pytest", "pip-audit", "jq"):
            stub = base / "bin" / tool
            stub.write_text(STUB)
            stub.chmod(0o755)
        calls = base / "calls"
        calls.touch()
        env = {**os.environ, "CALLS": str(calls), "FAIL": fail}
        env["PATH"] = f"{base / 'bin'}{os.pathsep}{env['PATH']}"
        result = subprocess.run(
            [shutil.which("bash"), str(base / "scripts/check.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return result, calls.read_text().splitlines()


class CheckGatesTest(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.script = (ROOT / "scripts/check.sh").read_text()

    def test_ci_runs_check_sh_and_every_gate_outside_it(self):
        self.assertEqual(ci_errors(self.workflow), [])

    def test_a_dropped_or_softened_ci_gate_is_caught(self):
        workflow = re.sub(r"@[0-9a-f]{40}\b", "@PIN", self.workflow)
        run = "        run: bash scripts/check.sh\n"
        changes = [
            (run, "        run: bash scripts/check.sh --fast\n"),
            (run, "        run: bash scripts/check.sh || true\n"),
            (run, run + "        continue-on-error: true\n"),
            ("    if: always()\n", ""),
            ("  validate:\n", "  validate:\n    if: false\n"),
            ('          test "$MATRIX"', '          exit 0\n          test "$MATRIX"'),
            ('          test "$HACS" = success', ""),
            ('          test "$CODEQL" = success', ""),
        ]
        for step in (step for steps in STEPS.values() for step in steps):
            first, _, rest = step.partition("\n")
            changes += [
                (step, "- run: true"),
                (step, step + "\n        if: false"),
                (step, f"{first}\n        if: false\n{rest}"),
            ]
        for old, new in changes:
            with self.subTest(old=old, new=new):
                self.assertIn(old, workflow)
                self.assertNotEqual(ci_errors(workflow.replace(old, new, 1)), [])

    def test_check_sh_runs_every_gate(self):
        result, calls = run_check(self.script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([gate for gate in GATES if gate not in calls], [])

    def test_check_sh_fails_when_any_gate_fails(self):
        for gate in GATES:
            with self.subTest(gate=gate):
                self.assertEqual(run_check(self.script, fail=gate)[0].returncode, 1)


if __name__ == "__main__":
    unittest.main()
