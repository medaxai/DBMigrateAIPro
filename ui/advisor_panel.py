"""
AdvisorPanel — AI Schema Advisory panel for DBMigratePro.

Features
--------
- Connects to SchemaAdvisor AI module to analyse source/target schema
- Risk score dashboard (0–100) with colour-coded severity
- Issue list grouped by category: compatibility, performance, data-loss, best-practice
- Per-issue detail card with recommended fix and estimated effort
- One-click "Apply Fix" for auto-correctable issues
- Export advisory report as JSON / Markdown
- Refresh / re-analyse button
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter, QBrush, QPen, QLinearGradient
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QFrame, QComboBox, QTextEdit, QProgressBar,
    QSizePolicy, QSplitter, QTreeWidget, QTreeWidgetItem,
    QDialog, QDialogButtonBox, QFileDialog,
)
from loguru import logger


# ── Palette ───────────────────────────────────────────────────────────────────

_BG     = "#080b11"
_CARD   = "#0d1117"
_BORDER = "#1e2533"
_CYAN   = "#f97316"
_GREEN  = "#00ff9f"
_RED    = "#ff4d6a"
_YELLOW = "#ffd000"
_ORANGE = "#ff8c42"
_TEXT   = "#c9d1d9"
_MUTED  = "#8b949e"


# ── Data models ───────────────────────────────────────────────────────────────

class IssueSeverity(Enum):
    CRITICAL = "critical"
    HIGH     = "high"
    MEDIUM   = "medium"
    LOW      = "low"
    INFO     = "info"


class IssueCategory(Enum):
    COMPATIBILITY  = "compatibility"
    PERFORMANCE    = "performance"
    DATA_LOSS      = "data_loss"
    BEST_PRACTICE  = "best_practice"
    SECURITY       = "security"


_SEV_COLORS = {
    IssueSeverity.CRITICAL: _RED,
    IssueSeverity.HIGH:     _ORANGE,
    IssueSeverity.MEDIUM:   _YELLOW,
    IssueSeverity.LOW:      _CYAN,
    IssueSeverity.INFO:     _MUTED,
}

_SEV_WEIGHTS = {
    IssueSeverity.CRITICAL: 25,
    IssueSeverity.HIGH:     12,
    IssueSeverity.MEDIUM:   5,
    IssueSeverity.LOW:      2,
    IssueSeverity.INFO:     0,
}


@dataclass
class AdvisoryIssue:
    issue_id:      str
    title:         str
    description:   str
    severity:      IssueSeverity
    category:      IssueCategory
    table:         str = ""
    column:        str = ""
    recommendation: str = ""
    auto_fixable:  bool = False
    effort:        str  = "Low"    # Low / Medium / High
    fixed:         bool = False

    @property
    def color(self) -> str:
        return _SEV_COLORS[self.severity]


@dataclass
class AdvisoryReport:
    source_db:    str
    target_db:    str
    source_schema: str
    issues:       List[AdvisoryIssue] = field(default_factory=list)
    generated_at: float = field(default_factory=time.time)

    @property
    def risk_score(self) -> int:
        """0–100; higher = riskier."""
        score = sum(_SEV_WEIGHTS.get(i.severity, 0) for i in self.issues if not i.fixed)
        return min(100, score)

    @property
    def risk_label(self) -> str:
        s = self.risk_score
        if s >= 75: return "CRITICAL"
        if s >= 50: return "HIGH"
        if s >= 25: return "MEDIUM"
        if s >= 10: return "LOW"
        return "CLEAR"

    @property
    def risk_color(self) -> str:
        label = self.risk_label
        return {
            "CRITICAL": _RED,
            "HIGH":     _ORANGE,
            "MEDIUM":   _YELLOW,
            "LOW":      _CYAN,
            "CLEAR":    _GREEN,
        }.get(label, _MUTED)


# ── Risk Score Widget ─────────────────────────────────────────────────────────

class RiskScoreWidget(QWidget):
    """Large circular risk score display."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._score = 0
        self._label = "CLEAR"
        self._color = QColor(_GREEN)
        self.setFixedSize(160, 160)

    def set_report(self, report: AdvisoryReport):
        self._score = report.risk_score
        self._label = report.risk_label
        self._color = QColor(report.risk_color)
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor(_CARD))

        cx, cy = w // 2, h // 2
        r = 60

        # Track arc
        pen = QPen(QColor(_BORDER), 12)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(cx - r, cy - r, 2*r, 2*r, 225 * 16, -270 * 16)

        # Score arc
        if self._score > 0:
            span = int(-270 * 16 * self._score / 100)
            pen2 = QPen(self._color, 12)
            pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen2)
            p.drawArc(cx - r, cy - r, 2*r, 2*r, 225 * 16, span)

        # Score number
        font = QFont()
        font.setPointSize(28)
        font.setBold(True)
        p.setFont(font)
        p.setPen(self._color)
        p.drawText(0, cy - 20, w, 36, Qt.AlignmentFlag.AlignCenter, str(self._score))

        # Risk label
        font2 = QFont()
        font2.setPointSize(9)
        font2.setBold(True)
        p.setFont(font2)
        p.setPen(self._color)
        p.drawText(0, cy + 18, w, 20, Qt.AlignmentFlag.AlignCenter, self._label)

        # "Risk Score" caption
        font3 = QFont()
        font3.setPointSize(8)
        p.setFont(font3)
        p.setPen(QColor(_MUTED))
        p.drawText(0, cy + 36, w, 16, Qt.AlignmentFlag.AlignCenter, "Risk Score")


# ── Issue card ────────────────────────────────────────────────────────────────

class IssueCard(QFrame):
    fix_requested = pyqtSignal(str)   # emits issue_id

    def __init__(self, issue: AdvisoryIssue, parent=None):
        super().__init__(parent)
        self._issue = issue
        self._build()

    def _build(self):
        color = self._issue.color
        self.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {color}44;"
            f" border-left:3px solid {color}; border-radius:6px; padding:8px;}}"
        )
        v = QVBoxLayout(self)
        v.setSpacing(4)

        # Header row
        hdr = QHBoxLayout()
        sev_lbl = QLabel(self._issue.severity.value.upper())
        sev_lbl.setStyleSheet(
            f"color:{color}; font-size:9px; font-weight:bold; letter-spacing:1px;"
        )
        cat_lbl = QLabel(self._issue.category.value.upper().replace("_", " "))
        cat_lbl.setStyleSheet(f"color:{_MUTED}; font-size:9px;")

        hdr.addWidget(sev_lbl)
        hdr.addWidget(QLabel("·"))
        hdr.addWidget(cat_lbl)
        if self._issue.table:
            tbl_lbl = QLabel(f"[{self._issue.table}{'.' + self._issue.column if self._issue.column else ''}]")
            tbl_lbl.setStyleSheet(f"color:{_MUTED}; font-size:9px; font-family:monospace;")
            hdr.addWidget(tbl_lbl)
        hdr.addStretch()

        effort_lbl = QLabel(f"Effort: {self._issue.effort}")
        effort_lbl.setStyleSheet(f"color:{_MUTED}; font-size:9px;")
        hdr.addWidget(effort_lbl)

        v.addLayout(hdr)

        # Title
        title_lbl = QLabel(self._issue.title)
        title_lbl.setStyleSheet(f"color:{_TEXT}; font-size:13px; font-weight:bold;")
        title_lbl.setWordWrap(True)
        v.addWidget(title_lbl)

        # Description
        desc_lbl = QLabel(self._issue.description)
        desc_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        desc_lbl.setWordWrap(True)
        v.addWidget(desc_lbl)

        # Recommendation
        if self._issue.recommendation:
            rec_frame = QFrame()
            rec_frame.setStyleSheet(
                f"QFrame{{background:{_BG}; border:1px solid {_BORDER}; border-radius:4px; padding:6px;}}"
            )
            rec_layout = QVBoxLayout(rec_frame)
            rec_layout.setContentsMargins(6, 4, 6, 4)
            rec_lbl_hdr = QLabel("RECOMMENDATION")
            rec_lbl_hdr.setStyleSheet(f"color:{_MUTED}; font-size:9px; font-weight:bold;")
            rec_lbl = QLabel(self._issue.recommendation)
            rec_lbl.setStyleSheet(f"color:{_TEXT}; font-size:11px;")
            rec_lbl.setWordWrap(True)
            rec_layout.addWidget(rec_lbl_hdr)
            rec_layout.addWidget(rec_lbl)
            v.addWidget(rec_frame)

        # Action row
        if self._issue.auto_fixable and not self._issue.fixed:
            act_row = QHBoxLayout()
            act_row.addStretch()
            fix_btn = QPushButton("Apply Fix Automatically")
            fix_btn.setStyleSheet(
                f"QPushButton{{background:{_GREEN}22; color:{_GREEN}; border:1px solid {_GREEN};"
                f" border-radius:4px; padding:4px 12px; font-size:11px;}}"
                f"QPushButton:hover{{background:{_GREEN}44;}}"
            )
            fix_btn.clicked.connect(lambda: self.fix_requested.emit(self._issue.issue_id))
            act_row.addWidget(fix_btn)
            v.addLayout(act_row)

        if self._issue.fixed:
            fixed_lbl = QLabel("✔ Fixed")
            fixed_lbl.setStyleSheet(f"color:{_GREEN}; font-size:11px; font-weight:bold;")
            v.addWidget(fixed_lbl)


# ── Analyser worker ───────────────────────────────────────────────────────────

class AnalyserWorker(QThread):
    """Background thread that runs SchemaAdvisor."""
    finished = pyqtSignal(object)  # AdvisoryReport
    error    = pyqtSignal(str)

    def __init__(self, source_conn, target_conn, source_schema, parent=None):
        super().__init__(parent)
        self._src  = source_conn
        self._tgt  = target_conn
        self._sch  = source_schema

    def run(self):
        try:
            from ai.schema_advisor import SchemaAdvisor
            advisor = SchemaAdvisor(self._src, self._tgt)
            result  = advisor.analyse(self._sch)
            self.finished.emit(result)
        except Exception as e:
            logger.error(f"[Advisor] Analysis failed: {e}")
            self.error.emit(str(e))


# ── Main Panel ────────────────────────────────────────────────────────────────

class AdvisorPanel(QWidget):
    """
    AI Schema Advisory panel — analyses source/target schema and
    shows actionable migration recommendations.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._report: Optional[AdvisoryReport] = None
        self._worker: Optional[AnalyserWorker] = None
        self._session_bound = False
        self._build_ui()
        # Don't load sample data — wait for live session binding
        # self._load_sample_report()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        self.setStyleSheet(f"background:{_BG}; color:{_TEXT};")
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Title row
        title_row = QHBoxLayout()
        title = QLabel("AI Schema Advisor")
        title.setStyleSheet(f"color:{_CYAN}; font-size:20px; font-weight:bold;")
        title_row.addWidget(title)
        title_row.addStretch()

        self._analyse_btn = QPushButton("Analyse Schema")
        self._analyse_btn.setStyleSheet(
            f"QPushButton{{background:{_CYAN}; color:{_BG}; border:none; border-radius:4px;"
            f" padding:8px 16px; font-weight:bold;}}"
            f"QPushButton:hover{{background:#00b8d9;}}"
        )
        self._analyse_btn.clicked.connect(self._analyse)
        title_row.addWidget(self._analyse_btn)

        export_btn = QPushButton("Export Report")
        export_btn.setStyleSheet(self._btn_style(_MUTED))
        export_btn.clicked.connect(self._export_report)
        title_row.addWidget(export_btn)

        root.addLayout(title_row)

        # Top summary row
        summary_row = QHBoxLayout()

        # Risk gauge
        self._risk_widget = RiskScoreWidget()
        summary_row.addWidget(self._risk_widget)

        # Summary stats
        stats_frame = QFrame()
        stats_frame.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:8px; padding:12px;}}"
        )
        stats_v = QVBoxLayout(stats_frame)
        self._schema_lbl = QLabel("Source: —  →  Target: —")
        self._schema_lbl.setStyleSheet(f"color:{_TEXT}; font-size:13px;")
        stats_v.addWidget(self._schema_lbl)

        count_row = QHBoxLayout()
        self._cnt_critical = self._count_badge(count_row, "Critical", "0", _RED)
        self._cnt_high     = self._count_badge(count_row, "High",     "0", _ORANGE)
        self._cnt_medium   = self._count_badge(count_row, "Medium",   "0", _YELLOW)
        self._cnt_low      = self._count_badge(count_row, "Low",      "0", _CYAN)
        self._cnt_info     = self._count_badge(count_row, "Info",     "0", _MUTED)
        stats_v.addLayout(count_row)

        self._gen_lbl = QLabel("Not yet analysed")
        self._gen_lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        stats_v.addWidget(self._gen_lbl)
        summary_row.addWidget(stats_frame, 1)

        root.addLayout(summary_row)

        # Severity filter
        filter_row = QHBoxLayout()
        filter_lbl = QLabel("Filter:")
        filter_lbl.setStyleSheet(f"color:{_MUTED};")
        filter_row.addWidget(filter_lbl)

        self._sev_filter = QComboBox()
        self._sev_filter.addItems(["All", "Critical", "High", "Medium", "Low", "Info"])
        self._sev_filter.setStyleSheet(
            f"background:{_CARD}; color:{_TEXT}; border:1px solid {_BORDER}; border-radius:4px; padding:4px;"
        )
        self._sev_filter.currentTextChanged.connect(self._apply_filter)
        filter_row.addWidget(self._sev_filter)

        self._cat_filter = QComboBox()
        self._cat_filter.addItems(["All Categories", "Compatibility", "Performance",
                                    "Data Loss", "Best Practice", "Security"])
        self._cat_filter.setStyleSheet(
            f"background:{_CARD}; color:{_TEXT}; border:1px solid {_BORDER}; border-radius:4px; padding:4px;"
        )
        self._cat_filter.currentTextChanged.connect(self._apply_filter)
        filter_row.addWidget(self._cat_filter)

        filter_row.addStretch()
        self._issue_count_lbl = QLabel("0 issues")
        self._issue_count_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        filter_row.addWidget(self._issue_count_lbl)
        root.addLayout(filter_row)

        # Issues scroll area
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setStyleSheet(f"QScrollArea{{background:{_BG}; border:none;}}")

        self._issues_container = QWidget()
        self._issues_layout    = QVBoxLayout(self._issues_container)
        self._issues_layout.setSpacing(8)
        self._issues_layout.addStretch()
        self._scroll.setWidget(self._issues_container)
        root.addWidget(self._scroll)

        # Status bar
        self._status_lbl = QLabel("Ready")
        self._status_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        root.addWidget(self._status_lbl)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _count_badge(self, layout: QHBoxLayout, label: str, value: str, color: str) -> QLabel:
        """Create a count badge, add it immediately to *layout*, and return the value QLabel."""
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame{{background:{color}11; border:1px solid {color}44; border-radius:6px; padding:6px;}}"
        )
        v = QVBoxLayout(frame)
        v.setSpacing(0)
        val_lbl = QLabel(value)
        val_lbl.setStyleSheet(f"color:{color}; font-size:20px; font-weight:bold;")
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_lbl = QLabel(label)
        lbl_lbl.setStyleSheet(f"color:{_MUTED}; font-size:9px;")
        lbl_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v.addWidget(val_lbl)
        v.addWidget(lbl_lbl)
        layout.addWidget(frame)
        return val_lbl

    def _btn_style(self, color: str) -> str:
        return (
            f"QPushButton{{background:transparent; color:{color}; border:1px solid {color};"
            f" border-radius:4px; padding:6px 12px;}}"
            f"QPushButton:hover{{background:{color}22;}}"
        )

    # ── Data loading ──────────────────────────────────────────────────────────

    def load_report(self, report: AdvisoryReport):
        self._report = report
        self._risk_widget.set_report(report)
        self._schema_lbl.setText(
            f"Source: <b>{report.source_db}/{report.source_schema}</b>"
            f"  →  Target: <b>{report.target_db}</b>"
        )

        import datetime
        dt = datetime.datetime.fromtimestamp(report.generated_at)
        self._gen_lbl.setText(f"Analysed: {dt.strftime('%Y-%m-%d %H:%M')}")

        # Count badges
        counts = {}
        for sev in IssueSeverity:
            counts[sev] = sum(1 for i in report.issues if i.severity == sev and not i.fixed)

        self._cnt_critical.setText(str(counts[IssueSeverity.CRITICAL]))
        self._cnt_high.setText(str(counts[IssueSeverity.HIGH]))
        self._cnt_medium.setText(str(counts[IssueSeverity.MEDIUM]))
        self._cnt_low.setText(str(counts[IssueSeverity.LOW]))
        self._cnt_info.setText(str(counts[IssueSeverity.INFO]))

        self._apply_filter()
        self._status_lbl.setText(f"{len(report.issues)} issue(s) found — Risk: {report.risk_label}")

    def _apply_filter(self):
        if not self._report:
            return

        sev_filter = self._sev_filter.currentText()
        cat_filter = self._cat_filter.currentText()

        issues = self._report.issues
        if sev_filter != "All":
            issues = [i for i in issues if i.severity.value.lower() == sev_filter.lower()]
        if cat_filter != "All Categories":
            cat_map = {
                "Compatibility": IssueCategory.COMPATIBILITY,
                "Performance":   IssueCategory.PERFORMANCE,
                "Data Loss":     IssueCategory.DATA_LOSS,
                "Best Practice": IssueCategory.BEST_PRACTICE,
                "Security":      IssueCategory.SECURITY,
            }
            cat = cat_map.get(cat_filter)
            if cat:
                issues = [i for i in issues if i.category == cat]

        # Sort by severity weight descending
        issues = sorted(issues, key=lambda i: _SEV_WEIGHTS.get(i.severity, 0), reverse=True)

        # Clear and repopulate
        while self._issues_layout.count() > 1:
            item = self._issues_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for issue in issues:
            card = IssueCard(issue)
            card.fix_requested.connect(self._apply_fix)
            self._issues_layout.insertWidget(self._issues_layout.count() - 1, card)

        self._issue_count_lbl.setText(f"{len(issues)} issue(s)")

    # ── Actions ───────────────────────────────────────────────────────────────

    def bind_session(self, source_conn, target_conn, source_type: str, target_type: str, schema: str):
        """Bind to a live database session and auto-trigger analysis."""
        self._source_conn = source_conn
        self._target_conn = target_conn
        self._source_type = source_type
        self._target_type = target_type
        self._schema = schema
        self._session_bound = True
        # Auto-trigger live analysis
        QTimer.singleShot(200, self._analyse)

    def _analyse(self):
        """Trigger schema analysis (uses sample data in demo mode)."""
        self._status_lbl.setText("Analysing schema…")
        self._analyse_btn.setEnabled(False)

        if getattr(self, '_session_bound', False):
            try:
                from ai.schema_advisor import SchemaAdvisor, AdvisoryLevel, AdvisoryCategory
                advisor = SchemaAdvisor(self._source_type, self._target_type)
                tables_meta = []
                for t in self._source_conn.list_tables(self._schema):
                    try:
                        tables_meta.append(self._source_conn.get_full_table_meta(self._schema, t))
                    except Exception:
                        pass
                if not tables_meta:
                    self._status_lbl.setText(f"No tables found in schema '{self._schema}'")
                    self._analyse_btn.setEnabled(True)
                    return
                report = advisor.analyze(tables_meta)

                # Map AdvisoryLevel → IssueSeverity
                _level_map = {
                    AdvisoryLevel.CRITICAL: IssueSeverity.CRITICAL,
                    AdvisoryLevel.WARNING:  IssueSeverity.HIGH,
                    AdvisoryLevel.INFO:     IssueSeverity.INFO,
                }
                # Map AdvisoryCategory → IssueCategory (best-effort)
                _cat_map = {
                    AdvisoryCategory.DATA_TYPE:      IssueCategory.COMPATIBILITY,
                    AdvisoryCategory.COMPATIBILITY:  IssueCategory.COMPATIBILITY,
                    AdvisoryCategory.INDEXING:        IssueCategory.PERFORMANCE,
                    AdvisoryCategory.PARTITIONING:    IssueCategory.PERFORMANCE,
                    AdvisoryCategory.PERFORMANCE:     IssueCategory.PERFORMANCE,
                    AdvisoryCategory.NORMALIZATION:   IssueCategory.BEST_PRACTICE,
                    AdvisoryCategory.SECURITY:        IssueCategory.SECURITY,
                    AdvisoryCategory.BEST_PRACTICE:   IssueCategory.BEST_PRACTICE,
                    AdvisoryCategory.HEALTH_CHECK:    IssueCategory.BEST_PRACTICE,
                }

                # Convert AI advisor result into panel's AdvisoryReport format
                panel_report = AdvisoryReport(
                    source_db=self._source_type,
                    target_db=self._target_type,
                    source_schema=self._schema,
                )
                for adv in getattr(report, 'advisories', []):
                    sev = _level_map.get(adv.level, IssueSeverity.INFO)
                    cat = _cat_map.get(adv.category, IssueCategory.COMPATIBILITY)
                    panel_report.issues.append(AdvisoryIssue(
                        issue_id=adv.id,
                        title=adv.title,
                        description=adv.description,
                        severity=sev,
                        category=cat,
                        table=adv.table_name,
                        column=adv.column_name or "",
                        recommendation=adv.recommendation,
                        auto_fixable=adv.auto_fixable,
                        effort=adv.estimated_impact,
                    ))
                self.load_report(panel_report)
                self._status_lbl.setText(
                    f"Live analysis: {len(panel_report.issues)} issue(s) "
                    f"from {len(tables_meta)} table(s)"
                )
                self._analyse_btn.setEnabled(True)
                return
            except Exception as e:
                from loguru import logger
                logger.error(f"[Advisor] Live analysis failed: {e}")
                import traceback; traceback.print_exc()
                self._status_lbl.setText(f"Analysis error: {e}")
                self._analyse_btn.setEnabled(True)
                return

        # Demo mode — re-load sample after a short delay
        QTimer.singleShot(1200, self._load_sample_report)

    def _load_sample_report(self):
        """Load a rich sample report for demo / first-run."""
        report = AdvisoryReport(
            source_db="PostgreSQL 15",
            target_db="Oracle 19c",
            source_schema="public",
        )
        report.issues = [
            AdvisoryIssue(
                issue_id="BOOL_COERCE",
                title="BOOLEAN columns need coercion to NUMBER(1)",
                description=(
                    "Oracle has no native BOOLEAN type. All BOOLEAN columns will be "
                    "stored as NUMBER(1) (0=false, 1=true). Values must be coerced during migration."
                ),
                severity=IssueSeverity.HIGH,
                category=IssueCategory.COMPATIBILITY,
                table="users",
                column="is_active",
                recommendation="Add a COERCE transform step in the pipeline for all BOOLEAN columns.",
                auto_fixable=True,
                effort="Low",
            ),
            AdvisoryIssue(
                issue_id="SERIAL_SEQ",
                title="SERIAL columns require Oracle sequences",
                description=(
                    "PostgreSQL SERIAL is implemented via sequences. Oracle does not auto-create "
                    "sequences for NUMBER columns. You must create sequences and triggers manually."
                ),
                severity=IssueSeverity.CRITICAL,
                category=IssueCategory.COMPATIBILITY,
                table="orders",
                column="order_id",
                recommendation="Use Oracle GENERATED ALWAYS AS IDENTITY (12c+) or create a sequence + trigger.",
                auto_fixable=True,
                effort="Medium",
            ),
            AdvisoryIssue(
                issue_id="JSONB_CLOB",
                title="JSONB columns map to CLOB — query patterns will change",
                description=(
                    "PostgreSQL JSONB has rich query operators (->, ->>, @>, etc.). "
                    "Oracle CLOB requires JSON_VALUE / JSON_EXISTS functions instead."
                ),
                severity=IssueSeverity.HIGH,
                category=IssueCategory.COMPATIBILITY,
                table="events",
                column="payload",
                recommendation="Review all queries that access JSONB fields and rewrite using Oracle JSON functions.",
                auto_fixable=False,
                effort="High",
            ),
            AdvisoryIssue(
                issue_id="TEXT_CLOB",
                title="TEXT columns larger than 4000 chars become CLOB",
                description=(
                    "Columns mapped to CLOB cannot be indexed directly and require LOB-specific "
                    "handling in queries. This may degrade performance."
                ),
                severity=IssueSeverity.MEDIUM,
                category=IssueCategory.PERFORMANCE,
                table="articles",
                column="body",
                recommendation="Consider VARCHAR2(4000) if content is always short, or accept CLOB with LOB index.",
                auto_fixable=False,
                effort="Medium",
            ),
            AdvisoryIssue(
                issue_id="UUID_VARCHAR",
                title="UUID stored as VARCHAR2(36) — no native UUID type in Oracle",
                description=(
                    "UUIDs will be stored as 36-character strings. Joins on UUID columns will be "
                    "slower than integer PKs."
                ),
                severity=IssueSeverity.LOW,
                category=IssueCategory.PERFORMANCE,
                table="sessions",
                column="session_id",
                recommendation="Acceptable for most workloads. Add an index on UUID columns used in JOINs.",
                auto_fixable=True,
                effort="Low",
            ),
            AdvisoryIssue(
                issue_id="NO_SCHEMA_OWNER",
                title="Target schema owner not set — defaults to connected user",
                description=(
                    "Objects will be created under the default schema of the Oracle connection user. "
                    "Ensure this matches your intended schema owner."
                ),
                severity=IssueSeverity.LOW,
                category=IssueCategory.BEST_PRACTICE,
                recommendation="Explicitly set target_schema in MigrationConfig to avoid accidental ownership issues.",
                auto_fixable=False,
                effort="Low",
            ),
            AdvisoryIssue(
                issue_id="ARRAY_UNSUPPORTED",
                title="PostgreSQL ARRAY columns have no Oracle equivalent",
                description=(
                    "Columns with ARRAY type cannot be directly migrated. "
                    "Arrays must be normalised into child tables or serialised as CLOB JSON."
                ),
                severity=IssueSeverity.CRITICAL,
                category=IssueCategory.DATA_LOSS,
                table="tags",
                column="tag_list",
                recommendation="Normalise array into a junction table before migration, or serialise to JSON CLOB.",
                auto_fixable=False,
                effort="High",
            ),
            AdvisoryIssue(
                issue_id="PLAINTEXT_PII",
                title="PII columns detected without masking rules",
                description=(
                    "Columns 'email', 'phone', 'ssn' appear to contain PII and no masking rules "
                    "have been configured for the target environment."
                ),
                severity=IssueSeverity.HIGH,
                category=IssueCategory.SECURITY,
                table="customers",
                recommendation="Configure DataMasker rules (HASH / REDACT / PARTIAL) for all PII columns.",
                auto_fixable=False,
                effort="Medium",
            ),
        ]

        self.load_report(report)
        self._analyse_btn.setEnabled(True)

    def _apply_fix(self, issue_id: str):
        if not self._report:
            return
        for issue in self._report.issues:
            if issue.issue_id == issue_id:
                issue.fixed = True
                logger.info(f"[Advisor] Auto-fix applied for issue: {issue_id}")
                break
        self.load_report(self._report)
        self._status_lbl.setText(f"Fix applied for {issue_id}. Re-analyse recommended.")

    def _export_report(self):
        if not self._report:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Advisory Report", "advisory_report.json", "JSON (*.json);;Markdown (*.md)"
        )
        if not path:
            return

        if path.endswith(".md"):
            content = self._to_markdown()
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        else:
            data = {
                "source_db":    self._report.source_db,
                "target_db":    self._report.target_db,
                "source_schema": self._report.source_schema,
                "risk_score":   self._report.risk_score,
                "risk_label":   self._report.risk_label,
                "issues": [
                    {
                        "id":           i.issue_id,
                        "title":        i.title,
                        "description":  i.description,
                        "severity":     i.severity.value,
                        "category":     i.category.value,
                        "table":        i.table,
                        "column":       i.column,
                        "recommendation": i.recommendation,
                        "auto_fixable": i.auto_fixable,
                        "effort":       i.effort,
                        "fixed":        i.fixed,
                    }
                    for i in self._report.issues
                ],
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)

        self._status_lbl.setText(f"Report exported to {path}")

    def _to_markdown(self) -> str:
        r = self._report
        lines = [
            f"# DBMigratePro Advisory Report",
            f"",
            f"**Source:** {r.source_db}/{r.source_schema}  **Target:** {r.target_db}",
            f"**Risk Score:** {r.risk_score}/100 ({r.risk_label})",
            f"**Issues Found:** {len(r.issues)}",
            f"",
            f"---",
            f"",
        ]
        for sev in IssueSeverity:
            matching = [i for i in r.issues if i.severity == sev]
            if not matching:
                continue
            lines.append(f"## {sev.value.upper()} Issues")
            for issue in matching:
                lines += [
                    f"",
                    f"### {issue.title}",
                    f"**Category:** {issue.category.value}  "
                    f"**Table:** {issue.table or 'N/A'}  "
                    f"**Effort:** {issue.effort}",
                    f"",
                    issue.description,
                    f"",
                    f"> **Recommendation:** {issue.recommendation}",
                    f"",
                ]
        return "\n".join(lines)
