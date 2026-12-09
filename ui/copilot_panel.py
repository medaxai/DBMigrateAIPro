"""
Copilot Panel — chat UI for DBMigrateAIPro's own AI (Migration Copilot, v1.2).

A docked chat surface over ``ai.copilot``: a transcript, an input box, and a
background worker that streams the assistant's reply token-by-token. Destructive
tool calls raise a confirmation dialog on the main thread before they run — the
same safety gate the CLI uses, surfaced visually.

By default the panel runs the local engine in knowledge mode (no DB). The main
window can call :meth:`bind_connectors` to enable the live discover/assess/plan/
execute tools against the currently-connected databases.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QLineEdit, QTextEdit, QFrame, QMessageBox,
)

from ai.providers.base import StreamEventKind

# ── Colours (match the rebranded app theme — see ui/theme.py) ───────────────
C_BG = "#0b0f1a"
C_PANEL = "#111827"
C_CARD = "#1a2336"
C_BORDER = "#2a3550"
C_TEXT = "#e5ebf5"
C_MUTED = "#67718d"
C_ACCENT = "#f97316"   # brand orange
C_USER = "#9d6fff"


# ── Background worker ─────────────────────────────────────────────────────────

class CopilotWorker(QThread):
    """Runs one agentic turn off the UI thread, streaming events back."""

    chunk = pyqtSignal(str)            # assistant text delta
    tool_started = pyqtSignal(str)     # tool name as it fires
    tool_result = pyqtSignal(object)   # ToolResult after the tool runs
    approval_needed = pyqtSignal(object)  # ToolCall awaiting user yes/no
    failed = pyqtSignal(str)
    done = pyqtSignal()

    def __init__(self, engine, message: str):
        super().__init__()
        self._engine = engine
        self._message = message
        self._approval_event = threading.Event()
        self._approval_result = False

    def provide_approval(self, approved: bool) -> None:
        """Called from the UI thread to answer an approval_needed prompt."""
        self._approval_result = approved
        self._approval_event.set()

    def _approval_callback(self, call) -> bool:
        self._approval_event.clear()
        self.approval_needed.emit(call)
        # Wait for the UI to answer (timeout → deny, never hang forever).
        if not self._approval_event.wait(timeout=300):
            return False
        return self._approval_result

    def run(self):
        try:
            for ev in self._engine.converse(
                self._message,
                approval_callback=self._approval_callback,
                on_tool_result=lambda r: self.tool_result.emit(r),
            ):
                if ev.kind == StreamEventKind.TEXT_DELTA and ev.text:
                    self.chunk.emit(ev.text)
                elif ev.kind == StreamEventKind.TOOL_CALL_START and ev.tool_call_name:
                    self.tool_started.emit(ev.tool_call_name)
                elif ev.kind == StreamEventKind.ERROR and ev.error:
                    self.failed.emit(ev.error)
        except Exception as exc:  # never let a worker crash take down the UI
            self.failed.emit(str(exc))
        finally:
            self.done.emit()


# ── Panel ─────────────────────────────────────────────────────────────────────

class CopilotChatPanel(QWidget):
    """Chat panel wrapping a CopilotEngine."""

    def __init__(self, engine: Any = None, parent=None):
        super().__init__(parent)
        if engine is None:
            from ai.copilot import build_live_copilot
            engine = build_live_copilot(autosave=True)
        self.engine = engine
        self._worker: Optional[CopilotWorker] = None
        self._assistant_buffer = ""
        self._setup_ui()

    # ── live-connector binding (optional) ────────────────────────────────────
    def bind_connectors(self, **kwargs) -> None:
        """Rebuild the engine with live connectors so tools run for real.

        Accepts the same kwargs as ``ai.copilot.build_live_copilot`` (e.g.
        source_connector, source_connector_cls, source_config, source_schema,
        target_*). Called by the main window once databases are connected.
        """
        from ai.copilot import build_live_copilot
        self.engine = build_live_copilot(**kwargs)
        self._append_system("Connected — live migration tools enabled.")

    # ── UI ────────────────────────────────────────────────────────────────
    def _setup_ui(self):
        self.setStyleSheet(f"background:{C_BG};")
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        header_row = QHBoxLayout()
        header = QLabel("🤖  Migration Copilot")
        header.setStyleSheet(f"color:{C_ACCENT}; font-size:18px; font-weight:700;")
        self._cost_label = QLabel("")
        self._cost_label.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        self._cost_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        header_row.addWidget(header)
        header_row.addStretch()
        header_row.addWidget(self._cost_label)

        sub = QLabel("DBMigrateAIPro's own AI — runs locally. No key, no cloud.")
        sub.setStyleSheet(f"color:{C_MUTED}; font-size:12px;")
        root.addLayout(header_row)
        root.addWidget(sub)

        self._transcript = QTextEdit()
        self._transcript.setReadOnly(True)
        self._transcript.setStyleSheet(
            f"background:{C_PANEL}; color:{C_TEXT}; border:1px solid {C_BORDER};"
            f"border-radius:10px; padding:12px; font-size:13px;"
        )
        root.addWidget(self._transcript, 1)

        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText("Ask about your migration…  ·  /help for commands")
        self._input.setStyleSheet(
            f"background:{C_CARD}; color:{C_TEXT}; border:1px solid {C_BORDER};"
            f"border-radius:8px; padding:10px; font-size:13px;"
        )
        self._input.returnPressed.connect(self._on_send)
        self._send_btn = QPushButton("Send")
        self._send_btn.setFixedWidth(90)
        self._send_btn.setStyleSheet(
            f"background:{C_ACCENT}; color:#ffffff; border:none; border-radius:8px;"
            f"padding:10px; font-weight:700;"
        )
        self._send_btn.clicked.connect(self._on_send)
        input_row.addWidget(self._input, 1)
        input_row.addWidget(self._send_btn)
        root.addLayout(input_row)

        self._append_system(
            "Hi — I'm the Migration Copilot. Ask me about assessing, planning, "
            "converting PL/SQL, validating, or running your Oracle→PostgreSQL migration."
        )
        self._update_meta()

    # ── session cost / token indicator (design §8) ──────────────────────────
    def _update_meta(self):
        m = self.engine.session.metadata
        tokens = m.total_input_tokens + m.total_output_tokens
        turns = sum(1 for t in self.engine.session.turns if t.role == "user")
        plural = "" if turns == 1 else "s"
        cost = float(m.total_estimated_cost_usd)
        self._cost_label.setText(
            f"session · {turns} turn{plural} · {tokens:,} tok · ${cost:.4f}"
        )

    # ── transcript helpers ───────────────────────────────────────────────────
    def _append_system(self, text: str):
        self._transcript.append(f"<span style='color:{C_MUTED};'>{text}</span><br>")

    def _append_user(self, text: str):
        self._transcript.append(
            f"<b style='color:{C_USER};'>You:</b> <span style='color:{C_TEXT};'>{_esc(text)}</span>"
        )

    def _begin_assistant(self):
        self._assistant_buffer = ""
        self._transcript.append(f"<b style='color:{C_ACCENT};'>Copilot:</b> ")

    def _append_assistant_chunk(self, text: str):
        # Append plain text to the end of the document (streaming feel).
        self._assistant_buffer += text
        cursor = self._transcript.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(text)
        self._transcript.setTextCursor(cursor)

    def _render_session(self):
        """Replay the engine's current session turns into the transcript
        (used after /load swaps in a saved conversation)."""
        self._transcript.clear()
        for turn in self.engine.session.turns:
            if turn.role == "user" and turn.user_message:
                self._append_user(turn.user_message)
            elif turn.role == "assistant":
                text = turn.assistant_text()
                if text:
                    self._begin_assistant()
                    self._append_assistant_chunk(text)

    # ── slash commands (parity with the CLI) ─────────────────────────────────
    def _handle_slash(self, text: str):
        from ai.copilot import handle_slash

        res = handle_slash(self.engine, text)
        if res.action == "cleared":
            self._transcript.clear()
            self._append_system("Conversation cleared — fresh session.")
            self._update_meta()
            return
        if res.action == "loaded":
            self._render_session()
            if res.message:
                self._append_system(res.message)
            self._update_meta()
            return
        if res.message:
            self._append_system(res.message)
        if res.action == "retry" and res.retry_text:
            self._send_text(res.retry_text)

    # ── send / stream ────────────────────────────────────────────────────────
    def _on_send(self):
        text = self._input.text().strip()
        if not text or (self._worker and self._worker.isRunning()):
            return
        self._input.clear()
        from ai.copilot import is_slash
        if is_slash(text):
            self._handle_slash(text)
            return
        self._send_text(text)

    def _send_text(self, text: str):
        # Licensing removed — conversations are unlimited and usage is unmetered,
        # so there are no size/allowance gates here.
        self._append_user(text)
        self._begin_assistant()
        self._set_busy(True)
        # Snapshot the cumulative ledger so _on_done can meter this turn's usage.
        m = self.engine.session.metadata
        self._usage_before = m.total_input_tokens + m.total_output_tokens

        self._worker = CopilotWorker(self.engine, text)
        self._worker.chunk.connect(self._append_assistant_chunk)
        self._worker.tool_started.connect(
            lambda name: self._transcript.append(
                f"<span style='color:{C_MUTED};'>  ⚙ using tool: {name}</span>"
            )
        )
        self._worker.tool_result.connect(self._on_tool_result)
        self._worker.approval_needed.connect(self._on_approval_needed)
        self._worker.failed.connect(self._on_failed)
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_tool_result(self, result):
        """Render a tool's result inline (the assess report, plan, summary…)."""
        if getattr(result, "success", False):
            body = _esc(result.content or "").replace("\n", "<br>&nbsp;&nbsp;&nbsp;")
            self._transcript.append(
                f"<span style='color:{C_MUTED};'>  ↳ {body}</span>"
            )
        else:
            err = _esc(getattr(result, "error", "") or "failed")
            self._transcript.append(
                f"<span style='color:#ff7a90;'>  ↳ {err}</span>"
            )

    def _on_approval_needed(self, call):
        # Main-thread confirmation dialog — the visual safety gate.
        resp = QMessageBox.question(
            self,
            "Confirm action",
            f"The Copilot wants to run '{call.name}', which changes data.\n\nProceed?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if self._worker:
            self._worker.provide_approval(resp == QMessageBox.StandardButton.Yes)

    def _on_failed(self, err: str):
        self._transcript.append(f"<span style='color:#ff4d6d;'>error: {_esc(err)}</span>")

    def _on_done(self):
        self._transcript.append("")  # newline after the turn
        self._set_busy(False)
        # Meter this turn's tokens against the Enterprise monthly allowance
        # (no-op on unmetered plans).
        before = getattr(self, "_usage_before", None)
        if before is not None:
            from ai.copilot import record_usage
            m = self.engine.session.metadata
            record_usage((m.total_input_tokens + m.total_output_tokens) - before)
            self._usage_before = None
        self._update_meta()

    def _set_busy(self, busy: bool):
        self._send_btn.setEnabled(not busy)
        self._input.setEnabled(not busy)
        self._send_btn.setText("…" if busy else "Send")


def _esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
