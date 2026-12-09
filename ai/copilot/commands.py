"""
Slash commands + session management for the Migration Copilot (design §13.5).

ChatGPT-style controls usable from the CLI (and reusable by the GUI):
``/help /clear /retry /cost /save /load /sessions /exit``. Kept UI-agnostic —
:func:`handle_slash` operates on a :class:`~ai.copilot.engine.CopilotEngine`
and returns a :class:`SlashResult` describing what to show and what action the
caller should take. No printing here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional

SLASH_HELP = (
    "Commands:\n"
    "  /help            show this help\n"
    "  /clear           start a fresh conversation\n"
    "  /retry           re-send your last message\n"
    "  /cost            show this session's token + cost estimate\n"
    "  /save [path]     save the session JSONL (default: ~/.dbmigratepro/sessions)\n"
    "  /load <id|path>  load a saved session and continue it\n"
    "  /sessions        list saved sessions\n"
    "  /model [name]    show/switch the AI provider; /model save persists it\n"
    "  /exit            quit"
)

# Sensible default model per provider when switching with just a name.
_DEFAULT_MODELS = {
    "dbmigrateai": "dbmigrateai-local",
    "anthropic": "claude-sonnet-4-5",
    "openai": "gpt-4o-mini",
    "groq": "llama-3.1-70b",
    "ollama": "llama3.1",
    "mock": "mock-1",
}

# The env var each BYO-key provider conventionally reads its key from.
_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "groq": "GROQ_API_KEY",
}


@dataclass
class SlashResult:
    handled: bool
    message: str = ""                 # text to show the user
    action: str = ""                  # "" | "exit" | "cleared" | "retry" | "loaded"
    retry_text: Optional[str] = None  # populated when action == "retry"


def is_slash(text: str) -> bool:
    return text.strip().startswith("/")


def _sessions_dir() -> Path:
    return Path.home() / ".dbmigratepro" / "sessions"


def _cost_summary(session) -> str:
    m = session.metadata
    last = m.last_call_at.strftime("%H:%M:%S") if m.last_call_at else "—"
    return (
        f"Session {session.session_id[:8]} · {len(session.turns)} turns\n"
        f"  input tokens  : {m.total_input_tokens:,}\n"
        f"  output tokens : {m.total_output_tokens:,}\n"
        f"  est. cost     : ${m.total_estimated_cost_usd}\n"
        f"  last activity : {last}"
    )


def list_sessions() -> List[dict]:
    """Metadata for saved sessions, newest first. Tolerant of bad files."""
    d = _sessions_dir()
    if not d.is_dir():
        return []
    out: List[dict] = []
    for f in d.glob("*.jsonl"):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
            header = json.loads(lines[0]) if lines else {}
            out.append({
                "id": header.get("session_id", f.stem),
                "project": header.get("project_id", "?"),
                "turns": max(0, len(lines) - 1),
                "mtime": f.stat().st_mtime,
                "path": str(f),
            })
        except Exception:
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _sessions_text() -> str:
    rows = list_sessions()
    if not rows:
        return "No saved sessions."
    lines = ["Saved sessions (newest first):"]
    for r in rows[:15]:
        when = datetime.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d %H:%M")
        lines.append(f"  {r['id'][:8]}  {r['turns']:>3} turns  {r['project']:<12} {when}")
    return "\n".join(lines)


def _resolve_session_path(token: str) -> Optional[Path]:
    token = token.strip()
    if not token:
        return None
    p = Path(token)
    if p.is_file():
        return p
    cand = _sessions_dir() / f"{token}.jsonl"
    if cand.is_file():
        return cand
    # allow a short id prefix
    for r in list_sessions():
        if r["id"].startswith(token):
            return Path(r["path"])
    return None


def handle_slash(engine, line: str) -> SlashResult:
    """Dispatch a slash command against *engine*. Returns what to show/do."""
    parts = line.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/help", "/?", "/h"):
        return SlashResult(True, SLASH_HELP)

    if cmd in ("/exit", "/quit", "/q"):
        return SlashResult(True, "", action="exit")

    if cmd == "/cost":
        return SlashResult(True, _cost_summary(engine.session))

    if cmd == "/clear":
        engine.reset()
        return SlashResult(True, "Conversation cleared — fresh session.", action="cleared")

    if cmd == "/retry":
        last = engine.last_user_message()
        if not last:
            return SlashResult(True, "Nothing to retry yet.")
        return SlashResult(True, "", action="retry", retry_text=last)

    if cmd == "/save":
        from .factory import default_session_path
        target = arg or default_session_path(engine.session.session_id)
        path = engine.session.save(target)
        return SlashResult(True, f"Saved session to {path}")

    if cmd == "/sessions":
        return SlashResult(True, _sessions_text())

    if cmd == "/load":
        path = _resolve_session_path(arg)
        if path is None:
            return SlashResult(True, f"No session matching '{arg}'. Try /sessions.")
        from .session import CopilotSession
        engine.session = CopilotSession.load(path)
        engine.autosave_path = str(path)
        return SlashResult(
            True,
            f"Loaded session {engine.session.session_id[:8]} ({len(engine.session.turns)} turns).",
            action="loaded",
        )

    if cmd == "/model":
        return _handle_model(engine, arg)

    return SlashResult(True, f"Unknown command '{cmd}'. Type /help.")


def _handle_model(engine, arg: str) -> SlashResult:
    from ai.providers import (
        ProviderConfig,
        ProviderError,
        available_providers,
        build_provider,
    )

    current = f"{engine.provider.name} ({engine.provider.model})"
    if not arg:
        avail = ", ".join(available_providers())
        return SlashResult(
            True,
            f"Active provider: {current}\nAvailable: {avail}\n"
            "Switch with: /model <name> [model]  ·  persist with: /model save  "
            "(BYO-key providers read their key from the env var / keyring).",
        )

    parts = arg.split(maxsplit=1)
    name = parts[0].lower()

    if name == "save":
        from .config import save_copilot_config
        cfg = ProviderConfig(
            provider=engine.provider.name,
            model=engine.provider.model,
            api_key_env=_KEY_ENV.get(engine.provider.name, ""),
        )
        path = save_copilot_config(cfg)
        return SlashResult(True, f"Saved {current} as the default provider → {path}")
    model = parts[1].strip() if len(parts) > 1 else _DEFAULT_MODELS.get(name, "")
    if name not in available_providers():
        return SlashResult(True, f"Unknown provider '{name}'. Available: {', '.join(available_providers())}.")

    # Licensing removed — every provider (incl. BYO-key cloud models) is freely
    # available; only a missing API key can still prevent a switch below.
    cfg = ProviderConfig(provider=name, model=model, api_key_env=_KEY_ENV.get(name, ""))
    try:
        provider = build_provider(cfg)
    except ProviderError as exc:
        return SlashResult(True, f"Couldn't switch to {name}: {exc}")

    engine.provider = provider
    engine.session.provider_name = provider.name
    engine.session.model = provider.model
    return SlashResult(True, f"Switched provider: {current} → {provider.name} ({provider.model}).")
