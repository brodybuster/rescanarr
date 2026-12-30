# Rescanarr development instructions

Inspect → Plan → Implement → Test → Document → Validate → Report, scaled to risk.
Inspect applicable nested instructions and actual code/tests. Preserve unrelated work;
keep behavior/tests/docs/changelog changes together. Report evidence/gaps.
Commit/push/release/deployment require current authorization.
Inspect branch/upstream and intended diffs before editing; preserve authentication.
Before authorized publication fetch/verify the configured upstream; never guess
destinations or force-push.

## Owners and constraints
Keep root Python modules and Docker packaging. [README.md](README.md) owns modes,
environment configuration and development checks. [docs/recovery.md](docs/recovery.md)
owns recovery policy and operator commands. [docs/migration.md](docs/migration.md)
owns cutover and rollback. [docs/diagnostics.md](docs/diagnostics.md) and its JSON
schema own the diagnostics contract. The Compose file is the deployment example.
Preserve the generic scheduler interface across consumers without editing other
repositories. Mock Radarr and SABnzbd in tests and keep validation offline.

## Documentation and verification
Keep user-visible changes in the Unreleased changelog until versioned. Update the
contract coverage table in README with affected tests. Run the README checks on
Python 3.11 with requirements installed. Validate Compose with
`docker compose config --quiet` and fictitious keys. For container changes run
`python3 tests/docker_smoke.py` on a host with Docker Engine. Migration verification
uses a read-only backup and temporary destination appdata. Report any unavailable
verification and preserve pre-publication approval boundaries.

## Release
README, Compose settings and container dependencies must match implementation.
Before authorized release verify applicable behavior/regressions and restart/
compatibility requirements. APP_VERSION, image tags and .github/workflows/publish.yml
are the version/publication sources: v* tag pushes publish images. Do not use tagging
as a check. Detailed build/recovery procedures belong in README.

Reuse checks only when tested code, dependencies, configuration and environment
match; rerun affected checks after changes, failures or coverage gaps. Missing
required verification blocks readiness. Report actual checks, docs impact, gaps
and source/image/deployment status separately. Do not publish or deploy as a test.
