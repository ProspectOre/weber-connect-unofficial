# AGENTS

Keep physical acceptance separate from source review and CI.

## Workspace and attribution

- Inherit `/Users/alec/Dev/AGENTS.md` when present; this file adds repository facts only.
- No AI attribution in commits, PR titles and bodies, reviews or comments (`ci` checks commits and PR titles); commit as the account owner; name branches by purpose.

## Test and release

- Test locally with the gate list in `CONTRIBUTING.md`; `.github/workflows/ci.yml` runs it for each supported Home Assistant version, plus the latest-HA smoke (`python scripts/ha_compatibility.py smoke`), the PR attribution check, Hassfest, HACS validation and actionlint.
- Release: no workflow; run `python scripts/validate_release.py`, then tag and publish the GitHub release for HACS by hand.
- Public builds are sequential: each published prerelease takes the next rc after the last published one (rc12, then rc13). Unpublished candidates keep that number and refresh its evidence instead of taking new ones.
- Keep the README release table and compatibility registry aligned with GitHub Releases.
- Retain stable release history and only the newest published beta. Retire that beta when its version becomes stable or a newer stable supersedes it. After each publication, prune superseded prerelease entries while preserving tags and referenced validation evidence.
