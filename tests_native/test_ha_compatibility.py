"""Tests for choosing the Home Assistant versions to test."""

from __future__ import annotations

import http.client
import json
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts import ha_compatibility as compat

COMMIT = "a747a9b4a62ce4f93586808124762b86f4078b5e"
CONFIG = compat.load_config()


@pytest.fixture
def pypi(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, object]]:
    """Serve metadata from memory: PyPI release maps and component manifests."""
    projects: dict[str, dict[str, object]] = {}

    def read(url: str) -> dict[str, object]:
        if url.endswith("/manifest.json"):
            package = {"bluetooth": "habluetooth", "usb": "serialx", "esphome": "aioesphomeapi"}
            return {"requirements": [f"{package[url.split('/')[-2]]}==1.2.3"]}
        project = url.split("/")[-2]
        versions = projects.get(project, projects["homeassistant"])
        return {"releases": versions}

    monkeypatch.setattr(compat, "_json_url", read)
    return projects


def released(*versions: str) -> dict[str, object]:
    return {version: [{"yanked": False}] for version in versions}


def test_a_new_release_is_tested_without_a_config_change(pypi) -> None:
    pypi["homeassistant"] = released("2026.9.4", "2026.12.3", "2026.12.0b7", "2026.12.10")
    lanes = compat.resolve(["minimum", "stable", "beta", "dev"], CONFIG, COMMIT)
    assert lanes == {
        "minimum": CONFIG["minimum"]["homeassistant"],
        "stable": "2026.12.10",
        "dev": COMMIT,
    }


def test_a_beta_is_tested_only_while_it_is_ahead_of_the_release(pypi) -> None:
    pypi["homeassistant"] = released("2026.12.3", "2027.1.0b2", "2027.1.0b10")
    assert compat.resolve(["stable", "beta"], CONFIG, None) == {
        "stable": "2026.12.3",
        "beta": "2027.1.0b10",
    }
    pypi["homeassistant"] |= released("2027.1.0")
    assert compat.resolve(["stable", "beta"], CONFIG, None) == {"stable": "2027.1.0"}


def test_withdrawn_and_empty_releases_are_skipped(pypi) -> None:
    pypi["homeassistant"] = released("2026.12.3") | {
        "2026.12.4": [{"yanked": True}],
        "2026.12.5": [],
    }
    assert compat.resolve(["stable"], CONFIG, None) == {"stable": "2026.12.3"}


def test_a_missing_test_package_fails_instead_of_testing_an_older_version(pypi) -> None:
    """The retired package fell behind and nothing said so."""
    pypi["homeassistant"] = released("2026.12.3", "2027.1.0b0")
    pypi["pytest-homeassistant"] = released("2026.12.3")
    assert compat.resolve(["stable", "beta"], CONFIG, None) == {
        "stable": "2026.12.3",
        "beta": "2027.1.0b0",
    }
    assert compat.requirements("stable", "2026.12.3", CONFIG)
    with pytest.raises(compat.CompatibilityError, match=r"no release for .* 2027\.1\.0b0"):
        compat.requirements("beta", "2027.1.0b0", CONFIG)


def test_each_lane_installs_the_test_package_that_matches_it(pypi) -> None:
    pypi["homeassistant"] = released("2026.12.3")
    minimum = compat.requirements("minimum", "ignored", CONFIG)
    assert "homeassistant==2026.7.2" in minimum
    assert "pytest-homeassistant-custom-component==0.13.346" in minimum
    assert "pytest-cov==7.1.0" in minimum
    assert not any(line.startswith("pytest-homeassistant[") for line in minimum)

    stable = compat.requirements("stable", "2026.12.3", CONFIG)
    assert stable[:2] == [
        "homeassistant==2026.12.3",
        "pytest-homeassistant[bluetooth]==2026.12.3",
    ]
    assert {"habluetooth==1.2.3", "serialx==1.2.3", "aioesphomeapi==1.2.3"} < set(stable)
    assert stable[-2:] == ["pytest-timeout", "pytest-cov"]

    core, package = compat.requirements("dev", COMMIT, CONFIG)[:2]
    archive = f"https://github.com/home-assistant/core/archive/{COMMIT}.tar.gz"
    assert core == f"homeassistant @ {archive}"
    assert package.endswith(f"{archive}#subdirectory=packages/pytest-homeassistant")


@pytest.mark.parametrize("ref", ["", "dev", COMMIT[:10], f"{COMMIT}/../x", None])
def test_a_failed_dev_lookup_fails_only_the_dev_lane(pypi, ref) -> None:
    pypi["homeassistant"] = released("2026.12.3")
    lanes = compat.resolve(["stable", "dev"], CONFIG, ref)
    assert lanes == {"stable": "2026.12.3", "dev": "unknown"}
    with pytest.raises(compat.CompatibilityError):
        compat.requirements("dev", lanes["dev"], CONFIG)
    with pytest.raises(compat.CompatibilityError):
        compat.requirements("dev", ref or "", CONFIG)


@pytest.mark.parametrize("version", ["2026.12", "2026.12.3 --pre", "2026.12.3\nevil==1"])
def test_only_versions_reach_pip(pypi, version) -> None:
    with pytest.raises(compat.CompatibilityError):
        compat.requirements("stable", version, CONFIG)


@pytest.mark.parametrize(
    "requirement", ["habluetooth>=1", "habluetooth==1.0; x", "--index-url=https://bad.invalid"]
)
def test_a_manifest_requirement_must_be_an_exact_pin(requirement) -> None:
    with (
        patch.object(compat, "_json_url", return_value={"requirements": [requirement]}),
        pytest.raises(compat.CompatibilityError, match="no exact pin"),
    ):
        compat._component_pins("2026.12.3")


def test_component_pins_must_agree_and_include_bluetooth() -> None:
    manifests = [{"requirements": ["habluetooth==1.0"]}, {"requirements": ["habluetooth==2.0"]}]
    with (
        patch.object(compat, "_json_url", side_effect=manifests),
        pytest.raises(compat.CompatibilityError, match="twice"),
    ):
        compat._component_pins("2026.12.3")
    with (
        patch.object(compat, "_json_url", return_value={}),
        pytest.raises(compat.CompatibilityError, match="no Bluetooth pins"),
    ):
        compat._component_pins("2026.12.3")


@pytest.mark.parametrize(
    "change",
    [
        lambda config: config.update(schema_version=1),
        lambda config: config.pop("tools"),
        lambda config: config["minimum"].pop("homeassistant"),
        lambda config: config["minimum"].update(serialx="1.8.2 --pre"),
        lambda config: config["tools"].update({"pytest-cov": 7}),
    ],
)
def test_a_malformed_config_is_refused(tmp_path: Path, change) -> None:
    config = json.loads(compat.DEFAULT_CONFIG.read_text(encoding="utf-8"))
    change(config)
    path = tmp_path / "matrix.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(compat.CompatibilityError):
        compat.load_config(path)


def test_metadata_reads_retry_an_outage_but_not_a_missing_page() -> None:
    url = "https://pypi.org/pypi/homeassistant/json"
    answer = MagicMock()
    answer.__enter__.return_value.read.return_value = b'{"releases": {}}'
    with (
        patch.object(compat.time, "sleep") as sleep,
        patch.object(compat.urllib.request, "urlopen") as urlopen,
    ):
        urlopen.side_effect = [OSError("offline"), http.client.IncompleteRead(b""), answer]
        assert compat._json_url(url) == {"releases": {}}
        assert sleep.call_count == 2

        urlopen.side_effect = OSError("offline")
        with pytest.raises(compat.CompatibilityError, match="offline"):
            compat._json_url(url)

        urlopen.reset_mock()
        urlopen.side_effect = urllib.error.HTTPError(url, 404, "missing", {}, None)
        with pytest.raises(compat.CompatibilityError, match="missing"):
            compat._json_url(url)
        assert urlopen.call_count == 1

    with pytest.raises(compat.CompatibilityError, match="Not an approved"):
        compat._json_url("https://evil.invalid/pypi/homeassistant/json")


def test_the_matrix_output_names_each_lane(pypi, capsys) -> None:
    pypi["homeassistant"] = released("2026.12.3", "2027.1.0b10")
    args = ["ha_compatibility.py", "matrix", "--lanes", "stable,beta,dev", "--dev-commit", COMMIT]
    with patch.object(compat.sys, "argv", args):
        assert compat.main() == 0
    output = capsys.readouterr().out
    assert output.startswith("matrix=") and output.count("\n") == 1
    assert json.loads(output.removeprefix("matrix="))["include"] == [
        {"lane": "stable", "version": "2026.12.3", "label": "Home Assistant stable (2026.12.3)"},
        {"lane": "beta", "version": "2027.1.0b10", "label": "Home Assistant beta (2027.1.0b10)"},
        {"lane": "dev", "version": COMMIT, "label": "Home Assistant dev (a747a9b4a6)"},
    ]
