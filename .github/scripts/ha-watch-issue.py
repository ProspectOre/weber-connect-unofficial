#!/usr/bin/env python3
"""Open, update or close the issues that report Home Assistant compatibility.

Usage: ha-watch-issue.py [--dry-run]   (in compatibility-watch.yml's report job)
Reads this run's jobs and keeps at most two open issues: one for supported
versions and one for the next Home Assistant (beta and dev). A new issue is
assigned to the repository owner, which notifies them; it closes by itself once
the same lanes pass. Standard library only.
"""

import json
import os
import subprocess
import sys

LABEL = "ha-compatibility"
RESOLVE = "Resolve Home Assistant versions"
CHANNELS = {
    "supported": (("minimum", "stable"), "Tests fail on a supported Home Assistant version"),
    "next": (("beta", "dev"), "Early warning: tests fail on the next Home Assistant version"),
}
MEANING = {
    "supported": "People can be running this version now. Don't publish a release until this passes.",
    "next": "This version is not released yet. It is a warning and blocks nothing.",
}


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def plan(jobs, issues, run_url):
    """Return the gh commands that make the open issues match this run's jobs."""
    results = {job["name"]: job["conclusion"] for job in jobs}
    commands = []
    for channel, (lanes, title) in CHANNELS.items():
        marker = f"<!-- ha-watch:{channel} -->"
        issue = next((i["number"] for i in issues if i["body"].startswith(marker)), None)
        prefixes = tuple(f"Home Assistant {lane} (" for lane in lanes)
        ran = {name: result for name, result in results.items() if name.startswith(prefixes)}
        if results.get(RESOLVE) != "success":
            # One alert is enough when no lane could start.
            if channel == "next":
                continue
            problem = "The check could not look up the Home Assistant versions, so nothing ran."
        elif not ran:
            problem = "No tests ran for these versions."
        else:
            failed = [name for name, result in ran.items() if result != "success"]
            problem = "\n".join(f"- {name}" for name in failed)
        if problem:
            body = f"{marker}\n{problem}\n\n{MEANING[channel]}\n\n[Test run]({run_url})\n\n"
            body += "Opened by the daily compatibility check. It closes when the tests pass."
            if issue:
                commands.append(["issue", "edit", str(issue), "--body", body])
            else:
                commands.append(
                    ["issue", "create", "--title", title, "--body", body, "--label", LABEL]
                )
        elif issue:
            passed = f"The tests pass again: {', '.join(ran)}. [Test run]({run_url})"
            commands.append(["issue", "close", str(issue), "--comment", passed])
    return commands


def main():
    repo, run = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    details = json.loads(gh("run", "view", run, "--repo", repo, "--json", "jobs,url"))
    # Only issues this workflow opened: anyone can copy the marker into their own.
    query = ("--state", "open", "--label", LABEL, "--author", "app/github-actions")
    issues = json.loads(gh("issue", "list", "--repo", repo, *query, "--json", "number,body"))
    commands = plan(details["jobs"], issues, details["url"])
    if "--dry-run" in sys.argv[1:]:
        print(json.dumps(commands, indent=2))
        return
    for command in commands:
        if command[1] == "create":
            about = "Automated Home Assistant compatibility check"
            gh("label", "create", LABEL, "--repo", repo, "--force", "--description", about)
            command = [*command, "--assignee", os.environ["GITHUB_REPOSITORY_OWNER"]]
        print(gh(*command, "--repo", repo).strip())


if __name__ == "__main__":
    main()
