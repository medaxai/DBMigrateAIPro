"""
DBMigrateAIProvider — DBMigrateAIPro's own, in-process AI brain.

This is the default Copilot provider and the product's AI identity. It runs a
local GGUF model via ``llama-cpp-python`` (in-process: no daemon, no API key,
no network, no data leaving the machine). When the model file isn't present or
``llama-cpp`` isn't installed, it answers from the deterministic built-in
:class:`RulesKnowledge` engine — so the assistant is always available and never
depends on an external AI service.

Model resolution (first hit wins):
  1. ``$DBMIGRATEAI_MODEL``                              (explicit override)
  2. ``~/.dbmigratepro/models/dbmigrateai.gguf``         (per-user install)
  3. ``<repo>/models/dbmigrateai.gguf``                  (bundled with the app)

The local model's streaming chunks are OpenAI-shaped, so we reuse the existing
``translate_openai_stream`` after wrapping dict chunks as attribute objects.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, List, Optional

from loguru import logger

from ai.providers.base import (
    BaseProvider,
    CancelToken,
    ProviderCapabilities,
    ProviderMessage,
    StreamEvent,
    ToolSchema,
)
from ai.providers.openai_provider import to_openai_messages, to_openai_tools, translate_openai_stream
from .rules_fallback import RulesKnowledge

# Cosmetic model id used for the (zero-cost) pricing entry.
LOCAL_MODEL_ID = "dbmigrateai-local"


def default_model_path() -> str:
    """Resolve where the local GGUF model lives (may not exist yet)."""
    override = os.environ.get("DBMIGRATEAI_MODEL")
    if override:
        return override

    user_path = Path.home() / ".dbmigratepro" / "models" / "dbmigrateai.gguf"
    if user_path.exists():
        return str(user_path)

    # Bundled location: <repo-root>/models/dbmigrateai.gguf
    bundled = Path(__file__).resolve().parents[2] / "models" / "dbmigrateai.gguf"
    if bundled.exists():
        return str(bundled)

    # Return the user path as the canonical default even when absent, so
    # callers get a sensible "where to put it" hint.
    return str(user_path)


def model_available(model_path: Optional[str] = None) -> bool:
    """True if a local model file exists AND llama-cpp can be imported."""
    path = model_path or default_model_path()
    if not os.path.exists(path):
        return False
    try:
        import llama_cpp  # noqa: F401
    except ImportError:
        return False
    return True


def _to_ns(obj: Any) -> Any:
    """Recursively wrap dicts/lists as attribute objects so the OpenAI-shaped
    translator (which uses ``getattr``) can consume llama-cpp's dict chunks."""
    if isinstance(obj, dict):
        return SimpleNamespace(**{k: _to_ns(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return [_to_ns(v) for v in obj]
    return obj


class DBMigrateAIProvider(BaseProvider):
    """The owned, self-contained provider. Local model + rules floor."""

    name = "dbmigrateai"

    capabilities = ProviderCapabilities(
        supports_tools=True,          # model-dependent; rules floor ignores tools
        supports_streaming=True,
        supports_prompt_cache=False,
        context_window=8192,
        max_output_tokens=2048,
    )

    def __init__(
        self,
        model_path: Optional[str] = None,
        *,
        n_ctx: int = 8192,
        n_gpu_layers: int = -1,
        allow_fallback: bool = True,
        knowledge: Optional[RulesKnowledge] = None,
    ) -> None:
        self.model = LOCAL_MODEL_ID
        self._model_path = model_path or default_model_path()
        self._n_ctx = n_ctx
        self._n_gpu_layers = n_gpu_layers
        self._allow_fallback = allow_fallback
        self._knowledge = knowledge or RulesKnowledge()
        self._llm = None  # lazily loaded llama_cpp.Llama

    # ── model loading ─────────────────────────────────────────────────────
    def has_model(self) -> bool:
        return model_available(self._model_path)

    def _load_model(self):
        if self._llm is not None:
            return self._llm
        from llama_cpp import Llama  # lazy; only when a model is actually present

        logger.info(f"[DBMigrateAI] Loading local model: {self._model_path}")
        self._llm = Llama(
            model_path=self._model_path,
            n_ctx=self._n_ctx,
            n_gpu_layers=self._n_gpu_layers,
            verbose=False,
        )
        return self._llm

    # ── Retrieval ─────────────────────────────────────────────────────────

    def _grounded(self):
        """The lazily-built retrieval answerer over the knowledge base."""
        g = getattr(self, "_grounded_answerer", None)
        if g is None:
            from ai.local.grounded import GroundedAnswerer

            g = GroundedAnswerer()
            self._grounded_answerer = g
        return g

    def _ground_system(self, system: str, messages: List[ProviderMessage]) -> str:
        """Append retrieved context for the latest question to *system*.

        Returns *system* unchanged when the corpus holds no strong evidence,
        or when retrieval fails — grounding is an improvement to the prompt,
        never a precondition for answering.
        """
        try:
            from ai.local.grounded import last_user_question

            question = last_user_question(messages)
            if not question:
                return system
            block = self._grounded().context_block(question)
            if not block:
                return system
            return (
                f"{system}\n\n"
                "Retrieved from the migration knowledge base for this "
                "question. Prefer it over recollection, and say so when you "
                "rely on it:\n"
                f"{block}"
            )
        except Exception as exc:
            logger.warning(f"[DBMigrateAI] prompt grounding skipped: {exc}")
            return system

    # ── Provider interface ────────────────────────────────────────────────
    def stream_completion(
        self,
        system: str,
        messages: List[ProviderMessage],
        tools: List[ToolSchema],
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        cancel: Optional[CancelToken] = None,
    ) -> Iterator[StreamEvent]:
        if self.has_model():
            try:
                yield from self._stream_model(
                    system, messages, tools,
                    temperature=temperature, max_tokens=max_tokens, cancel=cancel,
                )
                return
            except Exception as exc:  # local inference failed — degrade, don't die
                logger.error(f"[DBMigrateAI] Local model error, falling back: {exc}")
                if not self._allow_fallback:
                    yield StreamEvent.err(str(exc))
                    return

        if self._allow_fallback:
            yield from self._stream_rules(messages, cancel=cancel)
        else:
            yield StreamEvent.err(
                f"No local model at {self._model_path} and fallback disabled. "
                "Install a GGUF model or enable the built-in knowledge engine."
            )

    def _stream_model(
        self,
        system: str,
        messages: List[ProviderMessage],
        tools: List[ToolSchema],
        *,
        temperature: float,
        max_tokens: int,
        cancel: Optional[CancelToken],
    ) -> Iterator[StreamEvent]:
        llm = self._load_model()
        # Ground the prompt before the first token rather than relying on the
        # model to call search_kb. A small local GGUF is the least likely
        # provider to tool-call reliably, and it is the one serving the free
        # default — so the retrieval it needs most was the retrieval it was
        # least able to ask for. An empty block when evidence is thin, so a
        # weak match never pushes irrelevant quotations into the prompt.
        system = self._ground_system(system, messages)
        kwargs: dict[str, Any] = {
            "messages": to_openai_messages(system, messages),
            "temperature": temperature,
            "max_tokens": min(max_tokens, self.capabilities.max_output_tokens),
            "stream": True,
        }
        if tools and self.capabilities.supports_tools:
            kwargs["tools"] = to_openai_tools(tools)

        raw = llm.create_chat_completion(**kwargs)
        # llama-cpp yields plain dicts; wrap them so the OpenAI translator works.
        yield from translate_openai_stream((_to_ns(chunk) for chunk in raw), cancel=cancel)

    def _stream_rules(
        self,
        messages: List[ProviderMessage],
        *,
        cancel: Optional[CancelToken],
    ) -> Iterator[StreamEvent]:
        """Deterministic built-in answer — no model, no network.

        Three tiers, strongest evidence first. The curated entry wins when it
        matches, because it is a hand-written house answer and beats anything
        assembled on the fly. Failing that, the knowledge base is retrieved
        from and quoted with citations: this path cannot call the ``search_kb``
        tool, so until now it answered from the curated list alone and the
        indexed corpus — quirk notes, shipped docs, every published article —
        went unread. Only when neither has evidence does the generic reply
        stand, and now it means "nothing in the corpus covers this" rather
        than "no curated entry matched".
        """
        last_user = next(
            (m.text for m in reversed(messages) if m.role == "user" and m.text), ""
        )
        answer = ""
        if self._knowledge.best_entry(last_user) is not None:
            answer = self._knowledge.respond(last_user)
        else:
            grounded = None
            try:
                grounded = self._grounded().answer(last_user)
            except Exception as exc:
                # This is the last tier before the user sees a reply. The
                # answerer guards its own retrieval, but anything else going
                # wrong here must still leave a usable chat rather than a
                # traceback mid-conversation.
                logger.warning(f"[DBMigrateAI] grounded answer skipped: {exc}")
            if grounded is not None:
                answer = grounded.body
                logger.info(
                    f"[DBMigrateAI] answered from the knowledge base "
                    f"(coverage {grounded.coverage:.2f}, "
                    f"{len(grounded.citations)} source(s))"
                )
            else:
                answer = self._knowledge.respond(last_user)
        # Stream it in word-ish chunks so the UI feels live.
        chunk = 24
        for i in range(0, len(answer), chunk):
            if cancel is not None:
                cancel.check()
            yield StreamEvent.text_delta(answer[i : i + chunk])
        yield StreamEvent.stop("end_turn")
