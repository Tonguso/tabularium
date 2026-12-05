# Security

Tabularium runs agents with access to a Telegram bot, model APIs, the local file system and a shell on the owner's
machine. Treat it as you would any automation with those rights.

- **Reporting.** Open a GitHub issue marked "security" for problems that do not expose a secret or a person, or
  contact the maintainer through the repository's profile for those that do.
- **Credentials.** All keys live in the home folder's `.env`, which is never committed, are stripped from model-directed
  child process environments (`child_env`), and are redacted from logs by `agent_logging`. In addition,
  `memory_store.contains_secret` actively rejects API keys, bearer/bot tokens and private keys at both memory-write and
  memory-exam boundaries. Never put credentials in skills, memory or prompts.
- **Prompt injection, provenance egress gating and action gates.** Content read from the web, email, documents or
  untrusted MCP servers is treated as data and marks the active turn with `_external_taint` (local file, memory and
  archive reads do not). While `_external_taint` is active, outbound network exfiltration, download-and-execute pipes
  (`curl -d/-F`, `iwr ... | iex`, `scp`, `nc`, `certutil -urlcache`, `requests.post`) and remote UNC writes are held for
  explicit owner approval while routine local commands run normally. Destructive commands and desktop control require
  explicit owner confirmation via durable parked actions, outbound email to any recipient not previously written or
  approved by the owner waits for the owner's yes with the exact message shown, and structured source figures reported in
  replies are checked against `actions/*.json` receipts via proof-carrying `citations`. External `[mcp_servers.<name>]`
  processes receive `tool_env()` (no `.env` keys unless explicitly listed in `env_passthrough`), park mutating calls when
  `confirm = true` or external taint is active, and are disabled on the `private` role. These controls reduce, and do not
  eliminate, prompt-injection risk.
- **Subprocess and filesystem isolation.** File tools are confined to each agent's own folder and configured
  `work_roots` (`core/boundary.py`), and engineering builds run in detached Git worktrees. On Linux (`bwrap`, probed
  once via `_bwrap_usable()` so hosts blocking unprivileged user namespaces degrade cleanly) and macOS (`sandbox-exec`),
  background worker shell commands execute inside a read-only root filesystem with writes restricted to
  `boundary.writable_roots()` when those utilities are installed; across Windows, UNC and POSIX paths, worker shell
  redirections (`>`, `>>`, `tee`, `Set-Content`, `Out-File`) are screened against `boundary.writable_roots()`, and on
  Windows worker subprocesses strip `.env` secrets and run inside kernel Job Objects enforcing
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, `JOBOBJECT_BASIC_UI_RESTRICTIONS` (blocking clipboard read/write, display/system
  changes, global atoms and `ExitWindows`), `DIE_ON_UNHANDLED_EXCEPTION` and a 64-child-process cap, while still sharing
  the OS account's NTFS ACLs. Run the agents under an OS account with no more rights than the work needs.
- **Role privacy.** The `private` role holds no shell, cannot delegate, cannot load `[mcp_servers]`, does not
  participate in the learning loop or shared `work_facts` store, and its memory and conversations are off limits to
  maintainers.
- **Owner check.** On Telegram, the agents answer only the user id in `OWNER_TELEGRAM_USER_ID` and refuse everyone else;
  in local browser mode (`LocalBot`), the dashboard binds solely to `127.0.0.1` with CSRF token verification.
