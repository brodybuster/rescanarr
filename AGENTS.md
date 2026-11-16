# Rescanarr development instructions

Inspect → Plan → Implement → Test → Document → Validate → Report, scaled to risk.
Inspect applicable nested instructions and actual code/tests. Preserve unrelated work;
keep behavior/tests/docs/changelog changes together. Report evidence/gaps.
Commit/push/release/deployment require current authorization.
Inspect branch/upstream and intended diffs before editing; preserve authentication.
Before authorized publication fetch/verify the configured upstream; never guess
destinations or force-push.

## Owners and constraints
Before changing functionality, read/preserve the affected authoritative sections below.
Keep root Python modules and Docker packaging. [README.md](README.md) owns behavior/eligibility,
architecture, configuration and operation; [config.yaml](config.yaml) and [docker-compose.yml](docker-compose.yml) own
examples. app.py handles Radarr behavior; scheduler.py scheduling/reload and
logging_setup.py logging. Read affected sources/README sections before changes.
Preserve scheduler interface compatibility across its consumers without editing
companion repositories outside scope. Mock Radarr/time; never trigger production
searches as a validation shortcut.

## Documentation and coverage
README sections fill technical/operator reference roles for this compact layout;
create distinct documents only when warranted. Add CHANGELOG.md for the next
user-visible change. Coverage owner: README behavior/configuration sections. A
compact feature/code/test/doc mapping and behavioral suite remain missing;
establish affected rows/tests when functionality changes. Syntax is not behavior
coverage. Add focused eligibility/queue/cooldown/scheduler regressions for affected behavior. Keep history separate; no empty placeholders or trivial HANDOFF updates.

## Commands and exceptions
Run from root with Dockerfile-compatible Python and requirements.txt dependencies:
```sh
python3 -m compileall -q app.py scheduler.py logging_setup.py
sh -n entrypoint.sh
git diff --check
```
For config changes: PyYAML syntax plus load_config/key/default checks. For container
changes: Compose validation without resolved-secret output and an isolated build/
smoke check when available. No test runner, formatter, linter or documentation
validator is configured; report the gap and do not invent successful coverage.
Avoid imposing a toolchain merely for this policy reduction.

## Release
README/config examples and container dependencies must match implementation.
Before authorized release verify applicable behavior/regressions and restart/
compatibility requirements. APP_VERSION, image tags and .github/workflows/publish.yml
are the version/publication sources: v* tag pushes publish images. Do not use tagging
as a check. Detailed build/recovery procedures belong in README.

Reuse checks only when tested code, dependencies, configuration and environment
match; rerun affected checks after changes, failures or coverage gaps. Missing
required verification blocks readiness. Report actual checks, docs impact, gaps
and source/image/deployment status separately. Do not publish or deploy as a test.
