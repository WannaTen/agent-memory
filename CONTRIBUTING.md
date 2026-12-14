# Contributing

Use Python 3.11 and the standard library. Run from the repository root.

```sh
python3 -m unittest discover -s tests
```

Tests use temporary storage and some open loopback HTTP servers. Add a regression test for each fix. For new adapters, include synthetic input and check session boundaries, repeat scans and redaction. Keep general JSONL support independent of vendor-specific tools.

Use a fresh data directory for manual testing. Do not include private logs, real memory examples, screenshots with personal information, credentials or backups. Describe changes to defaults, upgrades and data handling in the pull request.
