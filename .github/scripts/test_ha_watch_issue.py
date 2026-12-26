"""Tests for the compatibility watch's issue updates."""

import importlib.util
import re
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("ha-watch-issue.py")
spec = importlib.util.spec_from_file_location("ha_watch_issue", SCRIPT)
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

URL = "https://example.invalid/run/1"
STABLE = "Home Assistant stable (2026.12.3)"
DEV = "Home Assistant dev (a747a9b4a6)"


def jobs(**changed):
    results = {"resolve": "success", "minimum": "success", "stable": "success", "dev": "success"}
    results |= changed
    names = {
        "resolve": watch.RESOLVE,
        "minimum": "Home Assistant minimum (2026.7.2)",
        "stable": STABLE,
        "dev": DEV,
    }
    return [{"name": names[key], "conclusion": result} for key, result in results.items() if result]


def issue(number, channel):
    return {"number": number, "body": f"<!-- ha-watch:{channel} -->\nold"}


class PlanTest(unittest.TestCase):
    def test_passing_lanes_open_nothing(self):
        self.assertEqual(watch.plan(jobs(), [], URL), [])

    def test_stable_failure_opens_one_blocking_issue_naming_the_version(self):
        ((*command, _, body, _, _),) = watch.plan(jobs(stable="failure"), [], URL)
        self.assertEqual(command[:3], ["issue", "create", "--title"])
        self.assertIn(f"- {STABLE}\n", body)
        self.assertIn(URL, body)
        self.assertIn("Don't publish a release", body)

    def test_dev_failure_is_a_separate_warning(self):
        ((_, _, _, title, _, body, _, _),) = watch.plan(jobs(dev="failure"), [], URL)
        self.assertIn("Early warning", title)
        self.assertIn(DEV, body)
        self.assertNotIn("Don't publish", body)

    def test_a_repeated_failure_updates_the_open_issue(self):
        (command,) = watch.plan(jobs(dev="timed_out"), [issue(7, "next")], URL)
        self.assertEqual(command[:3], ["issue", "edit", "7"])

    def test_a_pass_closes_only_its_own_issue(self):
        found = [issue(6, "supported"), issue(7, "next")]
        (command,) = watch.plan(jobs(stable="failure"), found, URL)[1:]
        self.assertEqual(command[:3], ["issue", "close", "7"])

    def test_an_unresolved_run_alerts_once_and_keeps_the_warning(self):
        lost = jobs(resolve="failure", minimum=None, stable=None, dev=None)
        (command,) = watch.plan(lost, [issue(7, "next")], URL)
        self.assertEqual(command[1], "create")
        self.assertIn("nothing ran", command[5])

    def test_a_lane_that_did_not_run_is_not_a_pass(self):
        (command,) = watch.plan(jobs(dev=None), [issue(7, "next")], URL)
        self.assertEqual(command[1], "edit")
        (command,) = watch.plan(jobs(stable="skipped"), [], URL)
        self.assertEqual(command[1], "create")

    def test_job_names_match_the_workflow(self):
        workflow = (SCRIPT.parents[1] / "workflows/compatibility-watch.yml").read_text()
        self.assertIn(f"    name: {watch.RESOLVE}\n", workflow)
        self.assertTrue(re.search(r"--lanes minimum,stable,beta,dev\b", workflow))


if __name__ == "__main__":
    unittest.main()
