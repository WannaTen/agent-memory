# Changelog

## 0.2.1 · 2026-12-15

- Added `amh setup --json` and installer prompts for the memory agent, model and summary preferences. Existing configurations and local indexing choices are preserved.
- Added Hub-side CLI detection and explicit selections for Codex, Claude Code, Droid, trusted commands and compatible APIs. Installing a client hook never selects a model.
- Added stage-specific feedback for model tests. Detection and saving do not invoke models.

## 0.2.0 · 2026-12-15

- Added local history previews, per-message boundaries and optional project limits. New stores default to new messages. Upgrades retain existing settings.
- Added a persistent digest queue, batch limits, progress, pause, resume and isolated retries.
- Added per-session overrides, delegated-session handling and optional keyword filtering for routine work.
- Added independent digest and memory model choices for CLI and compatible APIs.
- Added project fact identities, conflict review and a read-only same-project duplicate report.

## Earlier preview

- The loopback-only Compose template now works without a password on trusted single-user hosts. Setting AMH_TOKEN still requires authentication for all clients.

- Added JSONL examples for tutoring and research agents and an HTTP recall quickstart.
- New installations leave sources, global instruction files and automatic model runs off. Explicit existing settings are retained.
- Remote access requires AMH_TOKEN, HTTPS at the proxy and exact allowed hostnames. Configuration writes require localhost. Update clients and health checks before restarting.
- Isolated the test database and added checks for accidental deletion outside the test root.
- Added a shared memory policy and recall evaluation tools.
