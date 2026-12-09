"""
DiagnosticsPanel — Enhanced issue diagnostics panel for DBMigratePro.

Features
--------
- Summary KPI badges: Total, Fixed, Pending, Critical, Intelligence Level
- Root Cause analysis cards with confidence bars and category badges
- Fix Timeline widget (custom QPainter-based horizontal timeline)
- Detailed issue list with severity badges, online solutions, and fix status
- Real-time update via AutoPilotStatus
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QFrame, QScrollArea, QProgressBar, QSizePolicy,
)
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QPainter, QColor, QPen, QFont, QBrush

from ai.autopilot import AutoPilotStatus, Phase
from ai.intelligence import IntelligenceLevel, RootCauseChain
from ai.issue_registry import MigrationIssue, Severity


# ── Palette ──────────────────────────────────────────────────────────────────

C_BG     = "#060912"
C_CARD   = "#0d1117"
C_BORDER = "#1e2533"
C_TEXT   = "#c9d1d9"
C_MUTED  = "#8b949e"
C_ACCENT = "#f97316"
C_GREEN  = "#2dba6e"
C_RED    = "#ff4d6a"
C_ORANGE = "#ff9f43"
C_YELLOW = "#ffd000"
C_PURPLE = "#a78bfa"

_SEV_COLORS = {
    Severity.CRITICAL: C_RED,
    Severity.HIGH:     C_ORANGE,
    Severity.MEDIUM:   C_YELLOW,
    Severity.LOW:      C_ACCENT,
}


# ── Root Cause Card ──────────────────────────────────────────────────────────

class RootCauseCard(QFrame):
    """Card displaying a single root cause cluster with confidence bar."""

    def __init__(self, chain: RootCauseChain, parent: QWidget | None = None):
        super().__init__(parent)
        self._chain = chain
        self._build()

    def _build(self):
        cat_color = {
            "schema":   C_PURPLE,
            "network":  C_ORANGE,
            "resource": C_YELLOW,
            "data":     C_ACCENT,
        }.get(self._chain.category, C_MUTED)

        self.setStyleSheet(
            f"QFrame{{background:{C_CARD}; border:1px solid {cat_color}44;"
            f" border-left:3px solid {cat_color}; border-radius:6px; padding:8px;}}"
        )
        v = QVBoxLayout(self)
        v.setSpacing(4)
        v.setContentsMargins(10, 8, 10, 8)

        # Header row: category badge + issue count
        hdr = QHBoxLayout()

        cat_badge = QLabel(self._chain.category.upper() if self._chain.category else "GENERAL")
        cat_badge.setStyleSheet(
            f"color:{cat_color}; font-size:9px; font-weight:bold; letter-spacing:1px;"
            f" background:{cat_color}11; border:1px solid {cat_color}44;"
            f" border-radius:3px; padding:2px 6px;"
        )
        hdr.addWidget(cat_badge)
        hdr.addStretch()

        count_lbl = QLabel(f"{self._chain.total_issues} issue(s)")
        count_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:9px;")
        hdr.addWidget(count_lbl)

        v.addLayout(hdr)

        # Root cause description
        desc_lbl = QLabel(self._chain.root_cause)
        desc_lbl.setStyleSheet(f"color:{C_TEXT}; font-size:12px; font-weight:bold;")
        desc_lbl.setWordWrap(True)
        v.addWidget(desc_lbl)

        # Confidence bar
        conf_row = QHBoxLayout()
        conf_label = QLabel("Confidence")
        conf_label.setStyleSheet(f"color:{C_MUTED}; font-size:9px;")
        conf_row.addWidget(conf_label)

        conf_bar = QProgressBar()
        conf_bar.setMinimum(0)
        conf_bar.setMaximum(100)
        conf_bar.setValue(int(self._chain.confidence * 100))
        conf_bar.setFixedHeight(6)
        conf_bar.setTextVisible(False)
        conf_bar.setStyleSheet(
            f"QProgressBar{{background:{C_BORDER}; border:none; border-radius:3px;}}"
            f"QProgressBar::chunk{{background:{cat_color}; border-radius:3px;}}"
        )
        conf_row.addWidget(conf_bar, 1)

        pct_lbl = QLabel(f"{int(self._chain.confidence * 100)}%")
        pct_lbl.setStyleSheet(f"color:{cat_color}; font-size:9px; font-weight:bold;")
        conf_row.addWidget(pct_lbl)

        v.addLayout(conf_row)

        # Fix sequence preview (if available)
        if self._chain.fix_sequence:
            fix_frame = QFrame()
            fix_frame.setStyleSheet(
                f"QFrame{{background:{C_BG}; border:1px solid {C_BORDER};"
                f" border-radius:4px; padding:4px;}}"
            )
            fix_v = QVBoxLayout(fix_frame)
            fix_v.setContentsMargins(6, 4, 6, 4)
            fix_v.setSpacing(2)

            fix_hdr = QLabel("FIX SEQUENCE")
            fix_hdr.setStyleSheet(
                f"color:{C_MUTED}; font-size:8px; font-weight:bold; letter-spacing:1px;"
            )
            fix_v.addWidget(fix_hdr)

            for idx, fix in enumerate(self._chain.fix_sequence[:3]):
                step_lbl = QLabel(f"{idx + 1}. {fix.description}")
                step_lbl.setStyleSheet(f"color:{C_TEXT}; font-size:10px;")
                step_lbl.setWordWrap(True)
                fix_v.addWidget(step_lbl)

            if len(self._chain.fix_sequence) > 3:
                more_lbl = QLabel(f"  +{len(self._chain.fix_sequence) - 3} more step(s)")
                more_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:9px; font-style:italic;")
                fix_v.addWidget(more_lbl)

            v.addWidget(fix_frame)


# ── Fix Timeline Widget ─────────────────────────────────────────────────────

@dataclass
class TimelineEvent:
    """A single event on the fix timeline."""
    timestamp: str
    label: str
    kind: str        # "detected", "attempted", "applied"


class FixTimelineWidget(QWidget):
    """Horizontal timeline showing issue detection, fix attempts, and resolutions."""

    DOT_RADIUS   = 6
    LINE_Y       = 30
    LABEL_OFFSET = 18
    MIN_SPACING  = 80

    _KIND_COLORS = {
        "detected":  C_RED,
        "attempted": C_YELLOW,
        "applied":   C_GREEN,
    }

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._events: List[TimelineEvent] = []
        self.setMinimumHeight(72)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    # ── Public ───────────────────────────────────────────────────────────

    def set_events(self, events: List[TimelineEvent]):
        self._events = list(events)
        min_w = max(200, len(self._events) * self.MIN_SPACING + 40)
        self.setMinimumWidth(min_w)
        self.update()

    def clear_events(self):
        self._events.clear()
        self.update()

    # ── Paint ────────────────────────────────────────────────────────────

    def paintEvent(self, _event):
        if not self._events:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        y = self.LINE_Y
        n = len(self._events)
        pad = 24
        usable = w - 2 * pad

        if n == 1:
            positions = [w // 2]
        else:
            spacing = usable / (n - 1)
            positions = [int(pad + i * spacing) for i in range(n)]

        # Connecting line
        if n > 1:
            line_pen = QPen(QColor(C_BORDER), 2)
            p.setPen(line_pen)
            p.drawLine(positions[0], y, positions[-1], y)

        # Dots and labels
        for idx, (ex, ev) in enumerate(zip(positions, self._events)):
            color = QColor(self._KIND_COLORS.get(ev.kind, C_MUTED))

            # Segment coloring between dots
            if idx > 0:
                prev_color = QColor(
                    self._KIND_COLORS.get(self._events[idx - 1].kind, C_MUTED)
                )
                seg_pen = QPen(prev_color, 2)
                p.setPen(seg_pen)
                p.drawLine(positions[idx - 1], y, ex, y)

            # Dot
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(color))
            p.drawEllipse(ex - self.DOT_RADIUS, y - self.DOT_RADIUS,
                          self.DOT_RADIUS * 2, self.DOT_RADIUS * 2)

            # Outer ring
            ring_pen = QPen(color, 2)
            p.setPen(ring_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(ex - self.DOT_RADIUS - 3, y - self.DOT_RADIUS - 3,
                          (self.DOT_RADIUS + 3) * 2, (self.DOT_RADIUS + 3) * 2)

            # Label below dot
            font = QFont()
            font.setPointSize(8)
            font.setBold(True)
            p.setFont(font)
            p.setPen(color)
            p.drawText(
                ex - 40, y + self.LABEL_OFFSET,
                80, 14, Qt.AlignmentFlag.AlignCenter,
                ev.label,
            )

            # Timestamp above dot
            ts_font = QFont()
            ts_font.setPointSize(7)
            p.setFont(ts_font)
            p.setPen(QColor(C_MUTED))
            p.drawText(
                ex - 40, y - self.DOT_RADIUS - 20,
                80, 12, Qt.AlignmentFlag.AlignCenter,
                ev.timestamp,
            )

        p.end()


# ── Diagnostic Issue Card ────────────────────────────────────────────────────

class DiagnosticIssueCard(QFrame):
    """Card displaying a single migration issue with full diagnostic detail."""

    def __init__(self, issue: MigrationIssue, solutions: list | None = None,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self._issue = issue
        self._solutions = solutions or []
        self._build()

    def _build(self):
        sev_color = _SEV_COLORS.get(self._issue.severity, C_MUTED)

        self.setStyleSheet(
            f"QFrame{{background:{C_CARD}; border:1px solid {sev_color}44;"
            f" border-left:3px solid {sev_color}; border-radius:6px; padding:8px;}}"
        )
        v = QVBoxLayout(self)
        v.setSpacing(4)
        v.setContentsMargins(10, 8, 10, 8)

        # Header row: severity badge, issue type, table.column
        hdr = QHBoxLayout()

        sev_badge = QLabel(self._issue.severity.value)
        sev_badge.setStyleSheet(
            f"color:{sev_color}; font-size:9px; font-weight:bold; letter-spacing:1px;"
            f" background:{sev_color}11; border:1px solid {sev_color}44;"
            f" border-radius:3px; padding:2px 6px;"
        )
        hdr.addWidget(sev_badge)

        sep = QLabel("\u00b7")
        sep.setStyleSheet(f"color:{C_MUTED};")
        hdr.addWidget(sep)

        type_lbl = QLabel(self._issue.issue_type.name.replace("_", " "))
        type_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:9px;")
        hdr.addWidget(type_lbl)

        if self._issue.table:
            loc = self._issue.table
            if self._issue.column:
                loc += f".{self._issue.column}"
            loc_lbl = QLabel(f"[{loc}]")
            loc_lbl.setStyleSheet(
                f"color:{C_MUTED}; font-size:9px; font-family:monospace;"
            )
            hdr.addWidget(loc_lbl)

        hdr.addStretch()

        if self._issue.fixed:
            fixed_badge = QLabel("FIXED")
            fixed_badge.setStyleSheet(
                f"color:{C_GREEN}; font-size:9px; font-weight:bold;"
                f" background:{C_GREEN}11; border:1px solid {C_GREEN}44;"
                f" border-radius:3px; padding:2px 6px;"
            )
            hdr.addWidget(fixed_badge)

        v.addLayout(hdr)

        # Message
        msg_lbl = QLabel(self._issue.message)
        msg_lbl.setStyleSheet(f"color:{C_TEXT}; font-size:12px; font-weight:bold;")
        msg_lbl.setWordWrap(True)
        v.addWidget(msg_lbl)

        # Fix applied
        if self._issue.fix_applied:
            fix_frame = QFrame()
            fix_frame.setStyleSheet(
                f"QFrame{{background:{C_GREEN}08; border:1px solid {C_GREEN}33;"
                f" border-radius:4px; padding:6px;}}"
            )
            fix_layout = QVBoxLayout(fix_frame)
            fix_layout.setContentsMargins(6, 4, 6, 4)
            fix_layout.setSpacing(2)

            fix_hdr = QLabel("FIX APPLIED")
            fix_hdr.setStyleSheet(
                f"color:{C_GREEN}; font-size:8px; font-weight:bold; letter-spacing:1px;"
            )
            fix_layout.addWidget(fix_hdr)

            fix_desc = QLabel(f"\u2713 {self._issue.fix_applied}")
            fix_desc.setStyleSheet(f"color:{C_GREEN}; font-size:11px;")
            fix_desc.setWordWrap(True)
            fix_layout.addWidget(fix_desc)

            v.addWidget(fix_frame)

        # Online solutions
        if self._solutions:
            sol_frame = QFrame()
            sol_frame.setStyleSheet(
                f"QFrame{{background:{C_BG}; border:1px solid {C_BORDER};"
                f" border-radius:4px; padding:6px;}}"
            )
            sol_layout = QVBoxLayout(sol_frame)
            sol_layout.setContentsMargins(6, 4, 6, 4)
            sol_layout.setSpacing(2)

            sol_hdr = QLabel("ONLINE SOLUTIONS")
            sol_hdr.setStyleSheet(
                f"color:{C_ACCENT}; font-size:8px; font-weight:bold; letter-spacing:1px;"
            )
            sol_layout.addWidget(sol_hdr)

            for sol in self._solutions[:3]:
                source_name = getattr(sol, "source_name", "Unknown")
                source_url = getattr(sol, "source_url", "")
                title = getattr(sol, "title", "")

                sol_row = QHBoxLayout()
                src_lbl = QLabel(source_name)
                src_lbl.setStyleSheet(
                    f"color:{C_ACCENT}; font-size:9px; font-weight:bold;"
                )
                sol_row.addWidget(src_lbl)

                title_lbl = QLabel(title[:80] + ("..." if len(title) > 80 else ""))
                title_lbl.setStyleSheet(f"color:{C_TEXT}; font-size:10px;")
                title_lbl.setWordWrap(True)
                sol_row.addWidget(title_lbl, 1)

                sol_layout.addLayout(sol_row)

                if source_url:
                    url_lbl = QLabel(source_url)
                    url_lbl.setStyleSheet(
                        f"color:{C_MUTED}; font-size:8px; font-family:monospace;"
                    )
                    url_lbl.setWordWrap(True)
                    sol_layout.addWidget(url_lbl)

            if len(self._solutions) > 3:
                more_lbl = QLabel(f"  +{len(self._solutions) - 3} more solution(s)")
                more_lbl.setStyleSheet(
                    f"color:{C_MUTED}; font-size:9px; font-style:italic;"
                )
                sol_layout.addWidget(more_lbl)

            v.addWidget(sol_frame)

        # Retry count (if retried)
        if self._issue.retry_count > 0:
            retry_lbl = QLabel(f"Retried {self._issue.retry_count} time(s)")
            retry_lbl.setStyleSheet(f"color:{C_ORANGE}; font-size:9px;")
            v.addWidget(retry_lbl)


# ── Section Header helper ────────────────────────────────────────────────────

def _section_header(text: str, color: str = C_ACCENT) -> QLabel:
    """Create a styled section header label."""
    lbl = QLabel(text)
    lbl.setStyleSheet(
        f"color:{color}; font-size:11px; font-weight:bold; letter-spacing:1px;"
        f" padding:4px 0;"
    )
    return lbl


# ── Main Panel ───────────────────────────────────────────────────────────────

class DiagnosticsPanel(QWidget):
    """
    Enhanced issue diagnostics panel — shows root cause analysis,
    fix timeline, and detailed issue cards with online solutions.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._last_status: Optional[AutoPilotStatus] = None
        self._build_ui()

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self):
        self.setStyleSheet(f"background:{C_BG}; color:{C_TEXT};")
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # ── Title row ────────────────────────────────────────────────────
        title_row = QHBoxLayout()
        title = QLabel("Issue Diagnostics")
        title.setStyleSheet(f"color:{C_ACCENT}; font-size:20px; font-weight:bold;")
        title_row.addWidget(title)
        title_row.addStretch()

        phase_lbl = QLabel("PHASE")
        phase_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:9px; letter-spacing:1px;")
        title_row.addWidget(phase_lbl)

        self._phase_lbl = QLabel("IDLE")
        self._phase_lbl.setStyleSheet(
            f"color:{C_ACCENT}; font-size:11px; font-weight:bold;"
            f" background:{C_ACCENT}11; border:1px solid {C_ACCENT}44;"
            f" border-radius:3px; padding:2px 8px;"
        )
        title_row.addWidget(self._phase_lbl)

        root.addLayout(title_row)

        # ── Summary KPI badges ───────────────────────────────────────────
        summary_frame = QFrame()
        summary_frame.setStyleSheet(
            f"QFrame{{background:{C_CARD}; border:1px solid {C_BORDER};"
            f" border-radius:8px; padding:12px;}}"
        )
        badge_row = QHBoxLayout(summary_frame)
        badge_row.setSpacing(8)

        self._cnt_total    = self._count_badge(badge_row, "Total",        "0", C_TEXT)
        self._cnt_fixed    = self._count_badge(badge_row, "Fixed",        "0", C_GREEN)
        self._cnt_pending  = self._count_badge(badge_row, "Pending",      "0", C_ORANGE)
        self._cnt_critical = self._count_badge(badge_row, "Critical",     "0", C_RED)
        self._cnt_intel    = self._count_badge(badge_row, "Intelligence", "--", C_ACCENT)

        root.addWidget(summary_frame)

        # ── Scrollable body ──────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(
            f"QScrollArea{{background:{C_BG}; border:none;}}"
            f"QScrollBar:vertical{{background:{C_BG}; width:8px; border:none;}}"
            f"QScrollBar::handle:vertical{{background:{C_BORDER}; border-radius:4px;}}"
            f"QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{{height:0;}}"
        )

        body = QWidget()
        self._body_layout = QVBoxLayout(body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(12)

        # ── Root Cause Section ───────────────────────────────────────────
        self._body_layout.addWidget(_section_header("ROOT CAUSE ANALYSIS"))

        self._root_cause_container = QWidget()
        self._root_cause_layout = QVBoxLayout(self._root_cause_container)
        self._root_cause_layout.setContentsMargins(0, 0, 0, 0)
        self._root_cause_layout.setSpacing(6)

        self._no_rc_label = QLabel("No root causes identified yet. Start a migration (AutoPilot) to see real-time diagnostics.")
        self._no_rc_label.setStyleSheet(f"color:{C_MUTED}; font-size:11px; padding:8px;")
        self._root_cause_layout.addWidget(self._no_rc_label)

        self._body_layout.addWidget(self._root_cause_container)

        # ── Fix Timeline Section ─────────────────────────────────────────
        self._body_layout.addWidget(_section_header("FIX TIMELINE"))

        timeline_frame = QFrame()
        timeline_frame.setStyleSheet(
            f"QFrame{{background:{C_CARD}; border:1px solid {C_BORDER};"
            f" border-radius:6px; padding:8px;}}"
        )
        tl_layout = QVBoxLayout(timeline_frame)
        tl_layout.setContentsMargins(8, 8, 8, 8)

        self._timeline = FixTimelineWidget()
        tl_layout.addWidget(self._timeline)

        self._no_tl_label = QLabel("No fix events recorded yet. Auto-fix events appear during migration.")
        self._no_tl_label.setStyleSheet(f"color:{C_MUTED}; font-size:11px; padding:4px;")
        tl_layout.addWidget(self._no_tl_label)

        self._body_layout.addWidget(timeline_frame)

        # ── Issue List Section ───────────────────────────────────────────
        self._body_layout.addWidget(_section_header("ISSUE DETAILS"))

        self._issue_container = QWidget()
        self._issue_layout = QVBoxLayout(self._issue_container)
        self._issue_layout.setContentsMargins(0, 0, 0, 0)
        self._issue_layout.setSpacing(6)

        self._no_issue_label = QLabel("No issues detected. Run a migration to populate diagnostics data.")
        self._no_issue_label.setStyleSheet(
            f"color:{C_MUTED}; font-size:11px; padding:8px;"
        )
        self._issue_layout.addWidget(self._no_issue_label)

        self._body_layout.addWidget(self._issue_container)

        # Stretch at bottom
        self._body_layout.addStretch()

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        # ── Status bar ───────────────────────────────────────────────────
        self._status_lbl = QLabel("Awaiting data")
        self._status_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:10px;")
        root.addWidget(self._status_lbl)

    # ── Badge helper (matches advisor_panel._count_badge) ────────────────

    def _count_badge(self, layout: QHBoxLayout, label: str,
                     value: str, color: str) -> QLabel:
        """Create a count badge, add to *layout*, return value QLabel."""
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame{{background:{color}11; border:1px solid {color}44;"
            f" border-radius:6px; padding:6px;}}"
        )
        v = QVBoxLayout(frame)
        v.setSpacing(0)
        v.setContentsMargins(8, 4, 8, 4)

        val_lbl = QLabel(value)
        val_lbl.setStyleSheet(
            f"color:{color}; font-size:20px; font-weight:bold;"
        )
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        lbl_lbl = QLabel(label)
        lbl_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:9px;")
        lbl_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        v.addWidget(val_lbl)
        v.addWidget(lbl_lbl)
        layout.addWidget(frame)
        return val_lbl

    # ── Public API ───────────────────────────────────────────────────────

    def ingest_event(self, event) -> None:
        """Self-driving intake: turn an engine bus event into a visible issue.

        Takes a `core.event_bus.EngineEvent` and updates the panel as if
        AutoPilot had reported it. This is the launch-time "auto-RCA"
        wire: when MigrationPanel publishes data.failed, this method
        renders a Diagnostics card without any human action.
        """
        # Lazy imports — don't pay for the dependency unless the wire fires.
        from core.event_bus import EventKind, Severity as _Sev
        from ai.issue_registry import IssueDetector, MigrationIssue, Severity, IssueType
        from ai.intelligence import IntelligenceLevel

        # Try the existing detector first — it pattern-matches the raw error
        # and gives back a MigrationIssue with the right type/severity.
        raw_error = event.payload.get("error", "") or ""
        table     = event.payload.get("table")
        column    = event.payload.get("column")

        try:
            issue = IssueDetector().detect(
                error=Exception(raw_error) if raw_error else Exception("unknown"),
                table=table, column=column,
            )
        except Exception:                                            # noqa: BLE001
            issue = MigrationIssue(
                issue_type=IssueType.UNKNOWN,
                severity=(Severity.CRITICAL if event.severity == _Sev.CRITICAL
                          else Severity.HIGH),
                table=table, column=column,
                message=f"{event.kind} on {table or 'unknown'}",
                raw_error=raw_error,
            )

        # Build a synthetic AutoPilotStatus snapshot so the existing render
        # machinery can show it without a separate code path.
        existing = self._last_status
        if existing is None:
            from ai.autopilot import AutoPilotStatus, Phase
            existing = AutoPilotStatus(
                phase=Phase.MIGRATING,
                phase_label="Live migration",
                progress_pct=0.0,
                current_table=table or "",
                tables_total=0, tables_done=0, tables_failed=0,
                rows_total=0, rows_done=0,
                throughput=0.0, elapsed_sec=0.0,
                issues_detected=0, issues_fixed=0, issues_critical=0,
                table_results=[], log_lines=[],
                plan=None, eta_seconds=0.0,
                started_at=None, finished_at=None,
                intelligence_level=IntelligenceLevel.SMART.name,
            )
        # Append the new issue; bump counters
        existing.issues_detected = (existing.issues_detected or 0) + 1
        if issue.severity == Severity.CRITICAL:
            existing.issues_critical = (existing.issues_critical or 0) + 1
        # Track in pending issues — re-uses the autopilot rendering path
        if not hasattr(existing, "issues") or existing.issues is None:
            existing.issues = []
        existing.issues.append(issue)
        # Phase reflects that we have an active failure
        if issue.severity == Severity.CRITICAL:
            existing.phase = Phase.FAILED
            existing.phase_label = "Failure detected"
        elif existing.phase not in (Phase.FAILED, Phase.FIXING):
            existing.phase = Phase.FIXING
            existing.phase_label = "Auto-RCA"

        self.update_status(existing)

    def update_status(self, status: AutoPilotStatus):
        """Refresh the panel with a new AutoPilotStatus snapshot."""
        self._last_status = status

        # Phase label
        self._phase_lbl.setText(status.phase.value)
        phase_color = {
            Phase.IDLE:              C_MUTED,
            Phase.DISCOVERING:       C_ACCENT,
            Phase.PLANNING:          C_ACCENT,
            Phase.PRE_FLIGHT:        C_YELLOW,
            Phase.AWAITING_APPROVAL: C_ORANGE,
            Phase.MIGRATING:         C_ACCENT,
            Phase.FIXING:            C_ORANGE,
            Phase.VALIDATING:        C_PURPLE,
            Phase.DONE:              C_GREEN,
            Phase.FAILED:            C_RED,
            Phase.PAUSED:            C_YELLOW,
        }.get(status.phase, C_MUTED)
        self._phase_lbl.setStyleSheet(
            f"color:{phase_color}; font-size:11px; font-weight:bold;"
            f" background:{phase_color}11; border:1px solid {phase_color}44;"
            f" border-radius:3px; padding:2px 8px;"
        )

        # KPI badges
        total = status.issues_detected
        fixed = status.issues_fixed
        pending = total - fixed - status.issues_critical
        if pending < 0:
            pending = 0
        critical = status.issues_critical

        self._cnt_total.setText(str(total))
        self._cnt_fixed.setText(str(fixed))
        self._cnt_pending.setText(str(pending))
        self._cnt_critical.setText(str(critical))
        self._cnt_intel.setText(status.intelligence_level)

        # Root causes
        self._rebuild_root_causes(status.root_causes)

        # Fix timeline
        self._rebuild_timeline(status)

        # Issue list
        self._rebuild_issues(status)

        # Status bar
        elapsed = f"{status.elapsed_sec:.1f}s" if status.elapsed_sec else "0.0s"
        self._status_lbl.setText(
            f"{status.phase_label}  |  {total} issue(s), "
            f"{fixed} fixed, {critical} critical  |  {elapsed}"
        )

    def clear(self):
        """Reset the panel to its initial empty state."""
        self._last_status = None

        self._phase_lbl.setText("IDLE")
        self._phase_lbl.setStyleSheet(
            f"color:{C_MUTED}; font-size:11px; font-weight:bold;"
            f" background:{C_MUTED}11; border:1px solid {C_MUTED}44;"
            f" border-radius:3px; padding:2px 8px;"
        )

        self._cnt_total.setText("0")
        self._cnt_fixed.setText("0")
        self._cnt_pending.setText("0")
        self._cnt_critical.setText("0")
        self._cnt_intel.setText("--")

        self._clear_layout(self._root_cause_layout)
        self._no_rc_label = QLabel("No root causes identified yet. Start a migration (AutoPilot) to see real-time diagnostics.")
        self._no_rc_label.setStyleSheet(
            f"color:{C_MUTED}; font-size:11px; padding:8px;"
        )
        self._root_cause_layout.addWidget(self._no_rc_label)

        self._timeline.clear_events()
        self._no_tl_label.setVisible(True)

        self._clear_layout(self._issue_layout)
        self._no_issue_label = QLabel("No issues detected. Run a migration to populate diagnostics data.")
        self._no_issue_label.setStyleSheet(
            f"color:{C_MUTED}; font-size:11px; padding:8px;"
        )
        self._issue_layout.addWidget(self._no_issue_label)

        self._status_lbl.setText("Awaiting data")

    # ── Internal rebuilders ──────────────────────────────────────────────

    def _rebuild_root_causes(self, root_causes: list):
        """Rebuild the root cause cards section."""
        self._clear_layout(self._root_cause_layout)

        if not root_causes:
            placeholder = QLabel("No root causes identified yet. Start a migration (AutoPilot) to see real-time diagnostics.")
            placeholder.setStyleSheet(
                f"color:{C_MUTED}; font-size:11px; padding:8px;"
            )
            self._root_cause_layout.addWidget(placeholder)
            return

        for chain in root_causes:
            if isinstance(chain, RootCauseChain):
                card = RootCauseCard(chain)
                self._root_cause_layout.addWidget(card)

    def _rebuild_timeline(self, status: AutoPilotStatus):
        """Rebuild the fix timeline from status data."""
        events: List[TimelineEvent] = []

        for tr in status.table_results:
            for issue in tr.issues:
                ts = ""  # timestamps not stored on MigrationIssue; use table name
                events.append(TimelineEvent(
                    timestamp=tr.table_name[:12],
                    label=issue.issue_type.name[:12],
                    kind="detected",
                ))
                if issue.fix_applied:
                    events.append(TimelineEvent(
                        timestamp=tr.table_name[:12],
                        label="Fix applied",
                        kind="applied",
                    ))
                elif issue.retry_count > 0:
                    events.append(TimelineEvent(
                        timestamp=tr.table_name[:12],
                        label="Retry",
                        kind="attempted",
                    ))

        if events:
            self._timeline.set_events(events[:20])  # cap at 20 dots
            self._no_tl_label.setVisible(False)
        else:
            self._timeline.clear_events()
            self._no_tl_label.setVisible(True)

    def _rebuild_issues(self, status: AutoPilotStatus):
        """Rebuild the issue detail cards."""
        self._clear_layout(self._issue_layout)

        all_issues: List[MigrationIssue] = []
        for tr in status.table_results:
            all_issues.extend(tr.issues)

        if not all_issues:
            placeholder = QLabel("No issues detected. Run a migration to populate diagnostics data.")
            placeholder.setStyleSheet(
                f"color:{C_MUTED}; font-size:11px; padding:8px;"
            )
            self._issue_layout.addWidget(placeholder)
            return

        # Sort: critical first, then high, medium, low
        sev_order = {
            Severity.CRITICAL: 0,
            Severity.HIGH:     1,
            Severity.MEDIUM:   2,
            Severity.LOW:      3,
        }
        all_issues.sort(key=lambda i: sev_order.get(i.severity, 99))

        # Build a map of issue_type -> online solutions (if available)
        solution_map: dict = {}
        for sol in status.online_solutions:
            for it in getattr(sol, "applicable_issue_types", []):
                solution_map.setdefault(it, []).append(sol)

        for issue in all_issues:
            solutions = solution_map.get(issue.issue_type, [])
            card = DiagnosticIssueCard(issue, solutions=solutions)
            self._issue_layout.addWidget(card)

    # ── Utility ──────────────────────────────────────────────────────────

    @staticmethod
    def _clear_layout(layout: QVBoxLayout):
        """Remove all widgets from a layout safely."""
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
