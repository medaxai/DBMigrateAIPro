# Migration Copilot — using a bring-your-own-key (BYO-key) provider

By default the Copilot runs DBMigrateAIPro's **own local model** — no key, no
cloud, nothing leaves your machine. If you'd rather use a frontier model (e.g.
you've paid for an OpenAI or Anthropic API), point the Copilot at it in three
steps. Your **API key is never stored by the app** — only the *name* of the
environment variable that holds it.

## 1. Set the key as an environment variable

| Provider  | Env var              | Example model           |
|-----------|----------------------|-------------------------|
| OpenAI    | `OPENAI_API_KEY`     | `gpt-4o-mini`, `gpt-4o` |
| Anthropic | `ANTHROPIC_API_KEY`  | `claude-sonnet-4-5`     |
| Groq      | `GROQ_API_KEY`       | `llama-3.1-70b`         |
| Ollama    | *(none — local)*     | `llama3.1` (needs Ollama running) |

Windows (PowerShell):
```powershell
$env:OPENAI_API_KEY = "sk-...your-key..."
```
macOS / Linux:
```bash
export OPENAI_API_KEY="sk-...your-key..."
```

## 2. Switch the Copilot to it

In the chat (CLI `python main.py copilot`, or the 🤖 Copilot tab):
```
/model openai                 # uses the default model for the provider
/model openai gpt-4o          # or pick an explicit model
```
`/model` with no argument shows the active provider and the list of available
ones. If the key isn't set, you'll get a clear message instead of a failure.

## 3. (Optional) Make it the default across launches

```
/model save
```
This writes your choice to `~/.dbmigratepro/copilot.toml` (provider, model, and
the **env-var name** — never the key). Next launch starts on that provider. If
the key isn't available at startup, the Copilot safely falls back to the local
model so it always starts.

## Notes
- The running **cost estimate** in the panel (and `/cost`) reflects the active
  provider's pricing — `$0.0000` on the local model, real numbers on a paid API.
- Key resolution order: environment variable → OS keyring → none. Nothing is
  ever logged.
- To go back to the local model: `/model dbmigrateai` (then `/model save` to
  persist).
