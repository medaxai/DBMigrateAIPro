"""DBMigrateAI: the Oracle -> PostgreSQL migration model, as a Python package.

    from dbmigrateai import MigrationModel

    m = MigrationModel()                       # rules + retrieval; GGUF if installed
    m.ask("How does Oracle's NVL2 convert to PostgreSQL?")
    m.convert(open("pkg_body.sql").read())     # deterministic PL/SQL -> PL/pgSQL, verified
    m.diagnose_cdc(status_path="cdc_status.json")

See ``MigrationModel`` for what each part does and what it never does.
"""
from __future__ import annotations

__version__ = "0.1.0"

from .model import Answer, Conversion, GenerativeModelRequired, MigrationModel  # noqa: E402


def pg_sandbox(cursor, search_path: str = "public", smoke: bool = True):
    """A rolled-back PostgreSQL sandbox for :meth:`MigrationModel.repair`."""
    from ._core.ai.repair_agent import pg_sandbox as _pg_sandbox
    return _pg_sandbox(cursor, search_path, smoke)


def build_provider(provider: str, model: str, *, api_key_env: str = "", endpoint: str = ""):
    """A cloud or local provider to pass as ``MigrationModel(provider=...)``:
    ``anthropic``, ``openai``, ``groq``, ``ollama`` (SDK extras required).
    The API key is read from the environment variable named by
    ``api_key_env`` (default: the provider's usual one), never passed in."""
    from ._core.ai.providers.base import ProviderConfig
    from ._core.ai.providers.registry import build_provider as _build
    return _build(ProviderConfig(provider=provider, model=model, api_key_env=api_key_env,
                                 endpoint=endpoint))


__all__ = ["MigrationModel", "Answer", "Conversion", "GenerativeModelRequired",
           "pg_sandbox", "build_provider", "__version__"]
