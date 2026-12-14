# Changelog

## Unreleased

- The loopback-only Compose template now works without a password on trusted single-user hosts. Setting AMH_TOKEN still requires authentication for all clients.

- Added JSONL examples for tutoring and research agents and an HTTP recall quickstart.
- New installations leave sources, global instruction files and automatic model runs off. Explicit existing settings are retained.
- Remote access requires AMH_TOKEN, HTTPS at the proxy and exact allowed hostnames. Configuration writes require localhost. Update clients and health checks before restarting.
- Isolated the test database and added checks for accidental deletion outside the test root.
- Added a shared memory policy and recall evaluation tools.
