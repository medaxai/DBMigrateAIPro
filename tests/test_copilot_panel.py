"""
Headless smoke tests for ui/copilot_panel.py (offscreen Qt — no window opens).

Drives the panel's worker synchronously with a MockProvider-backed engine so we
verify streaming, tool surfacing, and the approval gate without a live event
loop, GPU, network, or database.
"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication                      # noqa: E402

from ai.copilot import CopilotEngine, CopilotSession, ToolRouter  # noqa: E402
from ai.copilot.live_adapter import LiveEngineAdapter             # noqa: E402
from ai.providers import MockProvider, text_response, tool_response  # noqa: E402
from ui.copilot_panel import CopilotChatPanel, CopilotWorker        # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _engine(provider):
    session = CopilotSession.new(
        project_id="p", provider_name="mock", model="mock-1", system_prompt="sys"
    )
    return CopilotEngine(provider, session, router=ToolRouter(adapter=LiveEngineAdapter()))


class TestCopilotPanel:
    def test_panel_instantiates(self, app):
        panel = CopilotChatPanel(engine=_engine(MockProvider(text_response("hi"))))
        assert panel.engine is not None

    def test_worker_streams_text(self, app):
        worker = CopilotWorker(_engine(MockProvider(text_response("Hello there", chunk=3))), "hi")
        chunks = []
        worker.chunk.connect(chunks.append)
        worker.run()  # synchronous (same thread) — slots fire inline
        assert "".join(chunks) == "Hello there"

    def test_worker_surfaces_tool_then_answer(self, app):
        provider = MockProvider([
            tool_response("discover_schema", {}),     # read-only, no approval
            text_response("Found 3 tables."),
        ])
        worker = CopilotWorker(_engine(provider), "what tables exist?")
        tools, chunks = [], []
        worker.tool_started.connect(tools.append)
        worker.chunk.connect(chunks.append)
        worker.run()
        assert "discover_schema" in tools
        assert "Found 3 tables." in "".join(chunks)

    def test_destructive_tool_requests_approval(self, app):
        provider = MockProvider([
            tool_response("execute_migration", {"tables": ["EMP"]}),  # needs approval
            text_response("Confirmed and done."),
        ])
        worker = CopilotWorker(_engine(provider), "migrate EMP")
        seen = {}

        def on_approval(call):
            seen["name"] = call.name
            worker.provide_approval(False)  # deny, like a user clicking "No"

        worker.approval_needed.connect(on_approval)
        worker.run()
        assert seen.get("name") == "execute_migration"

    def test_tool_result_renders_in_transcript(self, app):
        # assess_table is read-only → runs without approval and returns content.
        from ai.copilot import CopilotEngine, CopilotSession, ToolRouter, DemoEngineAdapter
        provider = MockProvider([
            tool_response("assess_table", {"schema": "HR", "table": "EMP"}),
            text_response("Assessment done."),
        ])
        session = CopilotSession.new(
            project_id="p", provider_name="mock", model="mock-1", system_prompt="sys"
        )
        engine = CopilotEngine(provider, session, router=ToolRouter(adapter=DemoEngineAdapter()))
        panel = CopilotChatPanel(engine=engine)
        panel._input.setText("assess HR.EMP")
        panel._on_send()
        panel._worker.wait(2000)
        app.processEvents()  # flush the worker's queued cross-thread signals
        body = panel._transcript.toPlainText()
        # the ↳ result line carries the adapter's assess summary text
        assert "↳" in body and "auto-convertible" in body

    def test_cost_indicator_updates_after_turn(self, app):
        panel = CopilotChatPanel(engine=_engine(MockProvider(text_response("hello there"))))
        # Initial state shows zero turns.
        assert "0 turn" in panel._cost_label.text()
        # Run a turn synchronously via the worker, then fire the done handler.
        panel._input.setText("hi")
        panel._on_send()
        panel._worker.wait(2000)
        panel._on_done()
        label = panel._cost_label.text()
        assert "1 turn" in label and "tok" in label and "$" in label

    def test_send_not_blocked_by_legacy_license_gates(self, app, monkeypatch):
        """Licensing removed — even if the legacy conversation-cap / allowance
        helpers report 'exceeded', sending proceeds and starts a worker (no
        upgrade/size-limit message). Guards against re-introducing gating."""
        import ai.copilot as copilot_pkg

        monkeypatch.setattr(copilot_pkg, "conversation_limit_exceeded", lambda s: True, raising=False)
        monkeypatch.setattr(copilot_pkg, "allowance_exceeded", lambda: True, raising=False)

        panel = CopilotChatPanel(engine=_engine(MockProvider(text_response("hi"))))
        panel._input.setText("one more question")
        panel._on_send()
        assert panel._worker is not None  # the turn was sent, not blocked
        panel._worker.wait(2000)
        panel._on_done()
        body = panel._transcript.toPlainText()
        assert "size limit" not in body
        assert "used up" not in body

    def test_slash_help_shows_in_transcript_no_worker(self, app):
        panel = CopilotChatPanel(engine=_engine(MockProvider(text_response("hi"))))
        panel._input.setText("/help")
        panel._on_send()
        body = panel._transcript.toPlainText()
        assert "Commands:" in body and "/clear" in body
        # a slash command must not kick off a streaming worker
        assert panel._worker is None

    def test_slash_clear_resets_session_and_transcript(self, app):
        panel = CopilotChatPanel(engine=_engine(MockProvider([text_response("ok")])))
        old_id = panel.engine.session.session_id
        panel.engine.assistant_reply("seed a turn")
        panel._input.setText("/clear")
        panel._on_send()
        assert panel.engine.session.session_id != old_id
        assert panel.engine.session.turns == []
        assert "cleared" in panel._transcript.toPlainText().lower()

    def test_bind_connectors_enables_live_tools(self, app):
        """The contract the main window relies on: after bind_connectors, the
        engine's tools reach the live connector."""
        from ai.providers import ToolCall

        class FakeConn:
            def list_tables(self, schema):
                return ["EMPLOYEES", "DEPARTMENTS"]

        panel = CopilotChatPanel(engine=_engine(MockProvider(text_response("hi"))))
        # Before binding: no source → discover fails through the gate.
        before = panel.engine.router.dispatch(ToolCall("c", "discover_schema", {}))
        assert before.success is False

        panel.bind_connectors(source_connector=FakeConn(), source_schema="HR")
        after = panel.engine.router.dispatch(ToolCall("c", "discover_schema", {"schema": "HR"}))
        assert after.success is True and "EMPLOYEES" in after.content
