# Agent Memory Hub

[中文](README.md) · [Agent setup guide (中文)](docs/agent-setup.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

Local-first, traceable memory for general-purpose AI agents. Let a tutor remember how you like to learn or a research assistant reuse your citation preferences. Review the original evidence, correct mistakes and retire outdated memories.

## What changed in 0.2

**For agents setting up a Hub**, run `python3 amh.py setup --json` against the verified Hub URL. On first setup, ask which Code Agent should organize long-term memory, which model to use (a named ID or the CLI default), and whether summaries should share both. Wait for the user's choices. Offer a trusted custom command, a compatible API or local indexing only. Preserve existing choices unless the user requests a change. Installing a hook for one client does not select it for memory processing.

The Hub checks its own PATH for Codex, Claude Code and Droid. Detection does not verify sign-in. Before deployment, `python3 amh.py setup --local` checks the current process only. The stock Docker image includes no model CLIs. Checking and saving choices do not call a model. Get permission before running tests or sending real transcripts.

New installations index authorized history locally and only summarize messages after the first successful scan of each source. Existing installs retain their rolling window. Open **Overview → Setup & processing** to choose separate digest and memory models, preview the message range, restrict projects, and set a digest call limit. The index can contain private transcripts even when model processing is disabled.

The durable queue supports pause, resume, and retry of failed sessions. In Sources you can choose summary only, local indexing, or experimental Chinese and English keyword filtering. The latter may miss useful conversations. Use Sessions to override an individual decision. Project facts can retain their identity across updates while preserving environment-specific exceptions.

## Try it locally

Run `docker compose up -d --build` and open http://127.0.0.1:8765. The default template only publishes to host loopback. No password or .env file is required on a trusted single-user machine. To require login set `AMH_TOKEN` in .env and sign in as `amh`. Existing passwords remain active. For model access, set `AMH_API_BASE` (including /v1) and optionally `AMH_API_KEY`, then rerun `docker compose up -d`. Select the API in **Overview → Setup & processing**, save a memory model ID and choose whether summaries should use a different model at that endpoint. Running the temporary demo may incur fees.

For a native install, export model variables in the shell or use a trusted CLI. The following steps import the examples into the selected store.

1. From the repository root run `python3 app.py` with Python 3.11. The server uses the standard library.
2. Open [the dashboard](http://127.0.0.1:8765). New installations have collection and automatic model runs disabled.
3. In **Sources**, add an enabled JSONL source named `demo` pointing at `examples/sessions`. Scan now. Expect two synthetic conversations and six messages.
4. To process these pre-existing examples in an isolated test store, select All history, preview and apply the scope. Indexing needs no model. To generate digests and memories, configure a trusted command in Settings that accepts a prompt on stdin and returns the requested JSON on stdout. By default, a session needs two user messages and 60 minutes of inactivity. Review where the command sends data before running it.
5. Run `python3 amh.py search astronomy` to search memories and digests. Results depend on what the model retained.

## Connect an agent

Write one JSONL file per conversation. Each line is a message such as `{"role":"user","content":"Ask one question at a time."}`. Optional fields include `timestamp` and `title`. Use the field mapping in Sources for other schemas.

Send JSON to `POST /api/recall`. Use `brief` at session start, `prompt` for relevant context, `search` for explicit lookup and `show` for evidence. Use a distinct session identifier per conversation.

```json
{"op":"search","agent":"tutor","session":"tutor-42","query":"astronomy","preview":true}
```

The response includes `text`, `ids` and `project`. An empty result is valid. Treat recalled material as historical context. Never infer permission to act from a memory.

## Privacy and deployment

Keep the default loopback listener. Anyone with access to the service can read sensitive data and modify memories. This is a single-user system. Setting `AMH_TOKEN` requires HTTP Basic authentication for all requests, with username `amh` and the token as password. Set the same variable for the CLI. Remote access requires HTTPS via a trusted proxy preserving the original Host, an exact hostname in `AMH_ALLOWED_HOSTS`, and a protected backend. Configuration changes require a local connection and a loopback Host.

Keep `data/`, backups and exported transcripts private. Archiving a memory retains history. Model providers may retain inputs independently. See [security guidance](SECURITY.md).

## License

[MIT](LICENSE)
