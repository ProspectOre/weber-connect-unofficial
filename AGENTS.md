# AGENTS

Keep physical acceptance separate from source review and CI.

## Workspace and attribution

- Inherit `/Users/alec/Dev/AGENTS.md` when present; this file adds repository facts only.
- Track work in Linear under the [Linear work-tracking workflow](https://github.com/ProspectOre/wiki/blob/main/workflows/linear-work-tracking.md); local copy: `/Users/alec/Dev/wiki/workflows/linear-work-tracking.md`.
- No AI attribution in commits, PR titles and bodies, reviews or comments (`ci` checks commits and PR titles); commit as the account owner; name branches by purpose.

## Test and release

- Test locally with `bash scripts/check.sh` (the gate list in `CONTRIBUTING.md`; the cloud Stop hook runs `--fast`). `.claude/settings.json` denies merging, history rewrites, discarding work and reading pairing material; it is a guard rail, not a boundary, so do not edit it, `.claude/hooks/` or `scripts/check.sh` to make a check pass. In `.github/workflows/ci.yml`, each supported Home Assistant version runs the lint, type, security, test, release, support-registry and dependency-audit commands; the last three (agent-text, delivery contract and its tests) run once, in the matrix job. CI also runs actionlint on the minimum version only, the latest-HA smoke (`python scripts/ha_compatibility.py smoke`), the PR attribution check, Hassfest and HACS validation.
- Release: no workflow; run `python scripts/validate_release.py`, then tag and publish the GitHub release for HACS by hand.
- Public builds are sequential: each published prerelease takes the next rc after the last published one (rc12, then rc13). Unpublished candidates keep that number and refresh its evidence instead of taking new ones.
- Keep the README release table and compatibility registry aligned with GitHub Releases.
- Retain stable release history and only the newest published beta. Retire that beta when its version becomes stable or a newer stable supersedes it. After each publication, prune superseded prerelease entries while preserving tags and referenced validation evidence.

## Working

- Run the tests for what you changed, once. Run the full suite once at the end.
- Do what I asked. If you notice other work worth doing, list it at the end and leave it alone.
