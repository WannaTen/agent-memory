# Security

The bundled Compose file sets AMH_DESKTOP=1 to allow authenticated configuration via a loopback Host through Docker. This grants command execution privileges to token holders. Keep the port published only on 127.0.0.1. Disable desktop mode before enabling any proxy or remote access.

This is a single-user service. Use a dedicated OS account, restricted data directory and trusted sources. Model and source commands have the process user's privileges. Keep secrets out of command arguments and configuration returned by the API.

Only use loopback on a trusted machine. For remote use set a strong random `AMH_TOKEN`, terminate TLS at a trusted reverse proxy, preserve the original Host, restrict access to the backend and configure exact allowed hostnames. Never forward untrusted requests as localhost. Authenticated clients can read the full store, trigger model runs and change or delete memories. Keep the token out of URLs and logs.

Report security concerns privately to the maintainer using the repository's private vulnerability reporting channel when available. If unavailable, request a private contact without posting sensitive details. Use synthetic reproductions. Never attach a database, real transcript, configuration file or access token.
