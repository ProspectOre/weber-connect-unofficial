#!/usr/bin/env python3
"""Choose the Home Assistant versions to test and print what each one installs.

Lanes:
  minimum  the oldest supported release, pinned in .github/ha-test-matrix.json
  stable   the newest release on PyPI
  beta     the newest beta on PyPI, while one is newer than the newest release
  dev      a commit of Home Assistant's dev branch

Only `minimum` is pinned. The others are looked up on every run, so a new Home
Assistant version is tested without a change here. They use pytest-homeassistant,
which Home Assistant publishes with every release and beta from 2026.11.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / ".github/ha-test-matrix.json"
LANES = ("minimum", "stable", "beta", "dev")
TEST_PACKAGE = "pytest-homeassistant"
# The components weber_connect needs or can use; their manifests hold exact pins.
COMPONENTS = ("bluetooth", "usb", "esphome")
RETRY_DELAYS = (2, 5, 15)

VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:b(\d+))?")
COMMIT = re.compile(r"[0-9a-f]{40}")
PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\[[A-Za-z0-9_,-]+\])?==([0-9][A-Za-z0-9.]*)")


class CompatibilityError(ValueError):
    """Raised when a version cannot be resolved or trusted."""


def _version_key(version: str) -> tuple[float, ...]:
    """Sort releases after their own betas."""
    match = VERSION.fullmatch(version)
    if not match:
        raise CompatibilityError(f"Not a Home Assistant release or beta: {version!r}")
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch), float("inf") if beta is None else int(beta)


def _json_url(url: str) -> dict[str, Any]:
    """Read public metadata, trying again after a network or server error."""
    if not url.startswith(
        ("https://pypi.org/pypi/", "https://raw.githubusercontent.com/home-assistant/core/")
    ):
        raise CompatibilityError(f"Not an approved metadata source: {url}")
    request = urllib.request.Request(
        url, headers={"User-Agent": "weber-connect-ha-compatibility/2"}
    )
    for delay in (*RETRY_DELAYS, None):
        try:
            # The check above allows only HTTPS PyPI and Home Assistant core.
            with urllib.request.urlopen(request, timeout=20) as response:  # nosec B310
                data = json.load(response)
            break
        except (OSError, json.JSONDecodeError) as exc:
            missing = isinstance(exc, urllib.error.HTTPError) and exc.code == 404
            if delay is None or missing:
                raise CompatibilityError(f"Could not read {url}: {exc}") from exc
            time.sleep(delay)
    if not isinstance(data, dict):
        raise CompatibilityError(f"Expected a JSON object at {url}")
    return data


def load_config(path: Path = DEFAULT_CONFIG) -> dict[str, dict[str, str]]:
    """Read the pinned lane, refusing anything but exact package versions."""
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CompatibilityError(f"Could not read {path}: {exc}") from exc
    if not isinstance(config, dict) or set(config) != {"schema_version", "minimum", "tools"}:
        raise CompatibilityError("The config must hold schema_version, minimum and tools")
    if config["schema_version"] != 2:
        raise CompatibilityError("The config must use schema_version 2")
    for section in ("minimum", "tools"):
        pins = config[section]
        if not isinstance(pins, dict) or not all(
            isinstance(version, str) and PIN.fullmatch(f"{package}=={version}")
            for package, version in pins.items()
        ):
            raise CompatibilityError(f"{section} must hold exact package versions")
    _version_key(config["minimum"].get("homeassistant", ""))
    return {"minimum": config["minimum"], "tools": config["tools"]}


def _published(project: str) -> set[str]:
    """Return the releases and betas of a PyPI project that can be installed."""
    releases = _json_url(f"https://pypi.org/pypi/{project}/json").get("releases")
    if not isinstance(releases, dict):
        raise CompatibilityError(f"PyPI lists no releases for {project}")
    return {
        version
        for version, files in releases.items()
        if VERSION.fullmatch(version) and any(not file.get("yanked") for file in files)
    }


def newest_versions(lanes: set[str]) -> dict[str, str]:
    """Return the newest release and beta for `lanes`; a beta counts only while it is ahead."""
    versions = sorted(_published("homeassistant"), key=_version_key)
    stable = next((version for version in reversed(versions) if "b" not in version), None)
    if stable is None:
        raise CompatibilityError("PyPI lists no Home Assistant release")
    newest = {"stable": stable}
    if versions[-1] != stable:
        newest["beta"] = versions[-1]
    newest = {lane: version for lane, version in newest.items() if lane in lanes}
    missing = set(newest.values()) - _published(TEST_PACKAGE)
    if missing:
        # Testing an older version instead would hide that the newest is untested.
        raise CompatibilityError(
            f"{TEST_PACKAGE} has no release for Home Assistant {', '.join(sorted(missing))}"
        )
    return newest


def resolve(lanes: list[str], config: dict[str, dict[str, str]], dev: str | None) -> dict[str, str]:
    """Return the version or commit to test for each requested lane that exists now."""
    found = {"minimum": config["minimum"]["homeassistant"]}
    if released := {"stable", "beta"} & set(lanes):
        found |= newest_versions(released)
    if "dev" in lanes:
        if not dev or not COMMIT.fullmatch(dev):
            raise CompatibilityError("The dev lane needs --dev-commit with a full commit hash")
        found["dev"] = dev
    return {lane: found[lane] for lane in lanes if lane in found}


def _component_pins(ref: str) -> dict[str, str]:
    """Return the exact versions Home Assistant itself installs for its components."""
    pins: dict[str, str] = {}
    for component in COMPONENTS:
        manifest = _json_url(
            "https://raw.githubusercontent.com/home-assistant/core/"
            f"{ref}/homeassistant/components/{component}/manifest.json"
        )
        for requirement in manifest.get("requirements", []):
            match = PIN.fullmatch(requirement)
            if not match:
                raise CompatibilityError(f"{component} has no exact pin: {requirement!r}")
            package, version = match.groups()
            if pins.setdefault(package, version) != version:
                raise CompatibilityError(f"Home Assistant {ref} pins {package} twice")
    if "habluetooth" not in pins:
        raise CompatibilityError(f"Home Assistant {ref} has no Bluetooth pins")
    return pins


def requirements(lane: str, version: str, config: dict[str, dict[str, str]]) -> list[str]:
    """Return pip requirements for one lane at the version `resolve` chose."""
    tools = [f"{package}=={pin}" for package, pin in config["tools"].items()]
    if lane == "minimum":
        return [*(f"{package}=={pin}" for package, pin in config["minimum"].items()), *tools]
    if lane == "dev":
        if not COMMIT.fullmatch(version):
            raise CompatibilityError("The dev lane needs a full commit hash")
        archive = f"https://github.com/home-assistant/core/archive/{version}.tar.gz"
        core = [
            f"homeassistant @ {archive}",
            f"{TEST_PACKAGE}[bluetooth] @ {archive}#subdirectory=packages/{TEST_PACKAGE}",
        ]
    else:
        _version_key(version)
        core = [f"homeassistant=={version}", f"{TEST_PACKAGE}[bluetooth]=={version}"]
    pins = [f"{package}=={pin}" for package, pin in _component_pins(version).items()]
    return [*core, *pins, *tools]


def command_matrix(args: argparse.Namespace) -> int:
    lanes = resolve(args.lanes, load_config(args.config), args.dev_commit)
    matrix = {
        "include": [
            {
                "lane": lane,
                "version": version,
                "label": f"Home Assistant {lane} ({version[:10]})",
            }
            for lane, version in lanes.items()
        ]
    }
    print(f"matrix={json.dumps(matrix, separators=(',', ':'))}")
    return 0


def command_requirements(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    version = args.version
    if version is None:
        version = resolve([args.lane], config, None).get(args.lane)
        if version is None:
            raise CompatibilityError("No Home Assistant beta is newer than the newest release")
    print("\n".join(requirements(args.lane, version, config)))
    return 0


def _lane_list(value: str) -> list[str]:
    lanes = value.split(",")
    if not set(lanes) <= set(LANES):
        raise argparse.ArgumentTypeError(f"lanes are {', '.join(LANES)}")
    return lanes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="pinned versions")
    commands = parser.add_subparsers(dest="command", required=True)
    matrix = commands.add_parser("matrix", help="print the GitHub Actions matrix output")
    matrix.add_argument("--lanes", type=_lane_list, required=True, help="comma-separated lanes")
    matrix.add_argument("--dev-commit", help="Home Assistant dev commit to test")
    matrix.set_defaults(run=command_matrix)
    needed = commands.add_parser("requirements", help="print pip requirements for a lane")
    needed.add_argument("--lane", choices=LANES, required=True)
    needed.add_argument("--version", help="version or dev commit; default: look it up")
    needed.set_defaults(run=command_requirements)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.run(args)
    except CompatibilityError as exc:
        print(f"HA compatibility check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
