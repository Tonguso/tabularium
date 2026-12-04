# Minimal example: one agent

The smallest Tabularium deployment is one agent in the coordinator slot, talking to one person in your local browser (`http://127.0.0.1:8220`) or on Telegram. An
agent is a folder of data in the installation's home; `tabularium init coordinator` writes it from the package's templates
([src/tabularium/templates](../../src/tabularium/templates)):

| File | What it is |
|---|---|
| `coordinator/SKILL.md` | The agent's identity and standing instructions: the system prompt the runtime loads at start |
| `coordinator/memory.md` | The memory file the agent reads on every turn and writes to with `remember` |
| `coordinator/agent.toml` | The agent's own settings: voice lines, ports, `work_roots`, `workers`, optional `[mcp_servers.<name>]`. Every key overrides a field of the role's default configuration; names and keys live in `roster.json` |
| `coordinator/routing.json` | The model routes, in order of preference; editable on the dashboard |
| `.env` | The installation's settings: one model key (or `/openai connect`) and optional Telegram user id / bot tokens |
| `POLICY.md` | The authority rules every agent carries in its prompt |

Steps, in an empty folder, with the package installed (see the main [README](../../README.md)):

```bat
tabularium init coordinator
```

Fill in one model key in `.env` (or sign in via `/openai connect` once running; add your Telegram user id and bot token if you want Telegram too), edit `coordinator/SKILL.md` so it describes you and
the agent you want, then:

```sh
tabularium run coordinator
```

Run `tabularium dashboard` in a second terminal and open <http://127.0.0.1:8220> to talk to the agent in your browser (or message your Telegram bot if configured). `/start` resets the conversation and reloads memory; `/memory` shows the memory file; `/tasks`
lists background work; the dashboard shows turns, tasks, the 7-day rolling correction trend, and anything waiting on your answer.

What the example deliberately leaves out: delegation (no librarian or engineer yet), the private agent, and any
skill beyond the identity file. Skills are folders under `coordinator/skills/` with a `SKILL.md` the agent loads when a task
matches; the repository ships the work-delegation skill as an example of the format.
