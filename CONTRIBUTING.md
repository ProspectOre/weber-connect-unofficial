# Contributing

Testing a grill or thermometer is a contribution. Use the [hardware trial
guide](docs/support/hardware-trials.md) for stable and beta testing, reports,
and diagnostics. The [compatibility matrix](docs/product-compatibility.md)
lists results by model, firmware, and integration version.

## Development setup

Use Python 3.14.2 or newer. The [test matrix](.github/ha-test-matrix.json)
pins matching Home Assistant, test plugin and transport dependencies for the
minimum and current full-suite lanes. Install each in a separate environment:

```bash
python3.14 -m venv .venv
. .venv/bin/activate
python scripts/ha_compatibility.py requirements --lane minimum > /tmp/weber-ha-requirements.txt
python -m pip install -r requirements-runtime.txt -r /tmp/weber-ha-requirements.txt \
  bandit==1.9.4 mypy==1.19.1 pip-audit==2.10.0 ruff==0.15.22
```

Repeat with `--lane current` in a separate environment. The `latest` lane runs
imports and pure-protocol smoke checks when the full HA test plugin lags behind
the latest core release; it does not establish full-suite compatibility.

Install `jq` for the CI-helper regression tests, then run the local gate:

```bash
ruff check custom_components tests_native scripts
ruff format --check custom_components tests_native scripts
mypy --python-version 3.14 --strict --ignore-missing-imports custom_components/weber_connect
bandit -q -r custom_components/weber_connect scripts
pytest -q --asyncio-mode=auto tests_native --cov=custom_components/weber_connect --cov-branch --cov-report=term-missing --cov-fail-under=100
python scripts/validate_release.py
python scripts/support.py validate
python scripts/support.py render --check
pip-audit --requirement requirements-runtime.txt --no-deps --disable-pip
python3 .github/scripts/agent-text-check.py .
python3 .github/scripts/delivery-contract.py .
python3 -B -m unittest discover -s .github/scripts -p test_delivery_contract.py
```

Hassfest and HACS validation run in GitHub Actions.

## CI routing

This public repository uses standard GitHub-hosted Ubuntu runners for CI and
CodeQL. `/review` uses the shared review runner, as in the other repositories.
Standard hosted runner minutes are
[free for public repositories](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
Required tests, HACS, Hassfest, security analysis, and exact-head review remain
merge requirements. Physical pairing and appliance acceptance are separate.

Leave AI attribution out of commits and PR text; `ci` warns on fork PRs and
the maintainer strips any left at merge.

## Design constraints

- Keep live telemetry on the authenticated cloud companion. Bluetooth is for
  physically confirmed setup only until peer-authenticated local status is
  documented and validated.
- Preserve physical confirmation for pairing.
- Never request the user's Weber email/password or extract phone secrets.
- Disconnect every GATT client in `finally`.
- Cloud authentication alone is insufficient; associate and scope access to
  the paired appliance.
- Stable unique IDs must not depend on which adapter or proxy is selected.
- Remote commands, Wi-Fi configuration, ignition, recipe installation/start,
  target changes, and grill-mode control are out of scope for 3.0.

## Maintaining compatibility evidence

Add focused regression tests for new protocol shapes. Record physical results
against the exact release and include the source. Use the
[triage process](docs/support/triage.md) for reported regressions and reports
posted in PR comments.
