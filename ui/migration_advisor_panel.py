"""
MigrationAdvisorPanel — desktop surface for the 95% / 5% honesty contract.

Lets the user load Oracle SQL files (or paste a snippet), runs
schema.migration_advisor.MigrationAdvisor on them, and renders:

  • a top summary band: total / auto-converted / gaps / auto %
  • a left list of auto-converted items
  • a right list of gaps, each with reason + suggestion + original Oracle text
  • Export → JSON / Markdown

Design notes
------------
- We deliberately do NOT touch the assessor / live DB connection here.
  This panel works on raw SQL files so it's useful pre-connection (during
  scoping calls) and post-connection (when reviewing assessment exports).
- The triage rule (file → construct kind) mirrors the CLI's `advise`
  command in main.py, so behaviour is consistent across surfaces.
"""
from __future__ import annotations

import json as _json
from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui  import QFont, QColor
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFileDialog,
    QListWidget, QListWidgetItem, QSplitter, QFrame, QPlainTextEdit,
    QMessageBox, QSizePolicy,
)

from schema.migration_advisor import (
    MigrationAdvisor, MigrationReport, MigrationGap, ConvertedItem,
)


# ── Brand palette (matches advisor_panel + main_window) ──────────────────────

_BG     = "#080b11"
_CARD   = "#0d1117"
_BORDER = "#1e2533"
_CYAN   = "#f97316"
_GREEN  = "#00ff9f"
_RED    = "#ff4d6a"
_YELLOW = "#ffd000"
_TEXT   = "#c9d1d9"
_MUTED  = "#8b949e"


# ── Triage helper ────────────────────────────────────────────────────────────

def _triage_files(paths: List[str]) -> dict:
    """Split a list of SQL file paths into the three buckets advisor accepts."""
    partitions: list[str] = []
    indexes:    list[str] = []
    plsql:      list[str] = []

    for p in paths:
        try:
            text = Path(p).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        head = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("--")
        ).lstrip().upper()

        if head.startswith(("CREATE BITMAP INDEX", "CREATE INDEX",
                            "CREATE UNIQUE INDEX")):
            indexes.append(text)
        elif "ORGANIZATION INDEX" in head:
            indexes.append(text)
        elif "PARTITION BY" in head:
            partitions.append(text)
        elif head.startswith((
            "CREATE OR REPLACE PROCEDURE", "CREATE PROCEDURE",
            "CREATE OR REPLACE FUNCTION",  "CREATE FUNCTION",
            "CREATE OR REPLACE PACKAGE",   "CREATE PACKAGE",
            "CREATE OR REPLACE TRIGGER",   "CREATE TRIGGER",
            "DECLARE", "BEGIN",
        )):
            plsql.append(text)
        else:
            plsql.append(text)
    return {"partitions": partitions, "indexes": indexes, "plsql": plsql}


# ── Panel ────────────────────────────────────────────────────────────────────

class MigrationAdvisorPanel(QWidget):
    """
    Desktop surface for MigrationAdvisor.

    Public API kept minimal so this panel can be embedded without coupling:
      • analyze_files(paths: list[str])  — programmatic entry point
      • current_report                    — last MigrationReport, or None
    """

    report_changed = pyqtSignal(object)  # emits MigrationReport

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.current_report: Optional[MigrationReport] = None
        self._build_ui()

    # ── UI construction ──────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        self.setStyleSheet(f"background:{_BG}; color:{_TEXT};")
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Title row
        title_row = QHBoxLayout()
        title = QLabel("Migration Gap Report")
        title.setStyleSheet(f"color:{_CYAN}; font-size:20px; font-weight:bold;")
        title_row.addWidget(title)

        subtitle = QLabel(
            "  · the 95 % / 5 % honesty contract — "
            "every gap shows reason and a concrete workaround."
        )
        subtitle.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        title_row.addWidget(subtitle)
        title_row.addStretch()

        load_btn = QPushButton("Load SQL Files…")
        load_btn.setStyleSheet(self._btn_primary())
        load_btn.clicked.connect(self._on_load_files)
        title_row.addWidget(load_btn)

        export_json = QPushButton("Export JSON")
        export_json.setStyleSheet(self._btn_secondary())
        export_json.clicked.connect(lambda: self._export("json"))
        title_row.addWidget(export_json)

        export_md = QPushButton("Export Markdown")
        export_md.setStyleSheet(self._btn_secondary())
        export_md.clicked.connect(lambda: self._export("markdown"))
        title_row.addWidget(export_md)

        root.addLayout(title_row)

        # Summary band — four cards: total, auto, gaps, auto %
        self._summary_band = QHBoxLayout()
        self._lbl_total = self._stat_card("Total objects",  "—", _TEXT)
        self._lbl_auto  = self._stat_card("Auto-converted", "—", _GREEN)
        self._lbl_gaps  = self._stat_card("Gaps",           "—", _YELLOW)
        self._lbl_pct   = self._stat_card("Auto %",         "—", _CYAN)
        for c in (self._lbl_total, self._lbl_auto, self._lbl_gaps, self._lbl_pct):
            self._summary_band.addWidget(c["frame"], 1)
        root.addLayout(self._summary_band)

        # Body — two side-by-side lists with detail panes underneath
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(2)

        # Left: auto-converted
        left = QFrame()
        left.setStyleSheet(self._card_style())
        left_v = QVBoxLayout(left)
        left_v.setContentsMargins(12, 12, 12, 12)
        left_lbl = QLabel("Auto-converted")
        left_lbl.setStyleSheet(f"color:{_GREEN}; font-size:13px; font-weight:bold;")
        left_v.addWidget(left_lbl)
        self._auto_list = QListWidget()
        self._auto_list.setStyleSheet(self._list_style())
        self._auto_list.itemSelectionChanged.connect(self._on_auto_selected)
        left_v.addWidget(self._auto_list, 2)

        self._auto_detail = QPlainTextEdit()
        self._auto_detail.setReadOnly(True)
        self._auto_detail.setStyleSheet(self._editor_style())
        self._auto_detail.setPlaceholderText("Select an item on the left to see the converted PG SQL.")
        left_v.addWidget(self._auto_detail, 3)

        # Right: gaps
        right = QFrame()
        right.setStyleSheet(self._card_style())
        right_v = QVBoxLayout(right)
        right_v.setContentsMargins(12, 12, 12, 12)
        right_lbl = QLabel("Gaps · review needed")
        right_lbl.setStyleSheet(f"color:{_YELLOW}; font-size:13px; font-weight:bold;")
        right_v.addWidget(right_lbl)
        self._gap_list = QListWidget()
        self._gap_list.setStyleSheet(self._list_style())
        self._gap_list.itemSelectionChanged.connect(self._on_gap_selected)
        right_v.addWidget(self._gap_list, 2)

        self._gap_detail = QPlainTextEdit()
        self._gap_detail.setReadOnly(True)
        self._gap_detail.setStyleSheet(self._editor_style())
        self._gap_detail.setPlaceholderText("Select a gap to see the reason, suggestion, and original Oracle SQL.")
        right_v.addWidget(self._gap_detail, 3)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([1, 1])
        root.addWidget(splitter, 1)

        # Status footer
        self._status = QLabel("Ready. Click \"Load SQL Files…\" to analyse Oracle DDL or PL/SQL.")
        self._status.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        root.addWidget(self._status)

    # ── Public API ───────────────────────────────────────────────────────────

    def analyze_files(self, paths: List[str]) -> MigrationReport:
        """Run the advisor on a list of file paths and update the UI."""
        buckets = _triage_files(paths)
        rep = MigrationAdvisor().report(**buckets)
        self.current_report = rep
        self._render(rep, len(paths))
        self.report_changed.emit(rep)
        return rep

    # ── Rendering ────────────────────────────────────────────────────────────

    def _render(self, rep: MigrationReport, n_files: int) -> None:
        self._lbl_total["value"].setText(str(rep.total))
        self._lbl_auto ["value"].setText(str(len(rep.auto_converted)))
        self._lbl_gaps ["value"].setText(str(len(rep.gaps)))
        self._lbl_pct  ["value"].setText(f"{rep.auto_pct}%")

        self._auto_list.clear()
        for c in rep.auto_converted:
            item = QListWidgetItem(f"[{c.construct}] {c.name or '(unnamed)'}")
            item.setData(Qt.ItemDataRole.UserRole, c)
            self._auto_list.addItem(item)

        self._gap_list.clear()
        for g in rep.gaps:
            item = QListWidgetItem(f"[{g.construct}] {g.name or '(unnamed)'}")
            item.setData(Qt.ItemDataRole.UserRole, g)
            self._gap_list.addItem(item)

        self._auto_detail.setPlainText("")
        self._gap_detail.setPlainText("")
        self._status.setText(
            f"Analysed {n_files} file(s) → {rep.summary()}"
        )

    # ── Event handlers ───────────────────────────────────────────────────────

    def _on_load_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Choose Oracle SQL files",
            "", "SQL files (*.sql);;All files (*.*)",
        )
        if not paths:
            return
        try:
            self.analyze_files(paths)
        except Exception as exc:                                # noqa: BLE001
            QMessageBox.critical(
                self, "Migration Advisor",
                f"Failed to analyse files:\n\n{exc}",
            )

    def _on_auto_selected(self) -> None:
        items = self._auto_list.selectedItems()
        if not items:
            return
        c: ConvertedItem = items[0].data(Qt.ItemDataRole.UserRole)
        body = []
        body.append(f"[{c.construct}] {c.name or '(unnamed)'}")
        body.append("")
        body.append("-- Converted PostgreSQL --")
        body.append(c.pg_sql or "")
        if c.warnings:
            body.append("")
            body.append("-- Warnings --")
            for w in c.warnings:
                body.append(f"  • {w}")
        self._auto_detail.setPlainText("\n".join(body))

    def _on_gap_selected(self) -> None:
        items = self._gap_list.selectedItems()
        if not items:
            return
        g: MigrationGap = items[0].data(Qt.ItemDataRole.UserRole)
        body = [
            f"[{g.construct}] {g.name or '(unnamed)'}",
            "",
            f"Reason     : {g.reason}",
            "",
            f"Suggestion : {g.suggestion}",
            "",
            "-- Original Oracle --",
            g.original or "",
        ]
        self._gap_detail.setPlainText("\n".join(body))

    def _export(self, fmt: str) -> None:
        rep = self.current_report
        if rep is None:
            QMessageBox.information(self, "Migration Advisor", "Load SQL files first.")
            return

        if fmt == "json":
            default = "migration_gap_report.json"
            filt = "JSON (*.json);;All files (*.*)"
        else:
            default = "migration_gap_report.md"
            filt = "Markdown (*.md);;All files (*.*)"

        path, _ = QFileDialog.getSaveFileName(self, "Export report", default, filt)
        if not path:
            return

        if fmt == "json":
            payload = {
                "summary": {
                    "total":          rep.total,
                    "auto_converted": len(rep.auto_converted),
                    "gaps":           len(rep.gaps),
                    "auto_pct":       rep.auto_pct,
                },
                "auto_converted": [
                    {"construct": c.construct, "name": c.name,
                     "warnings": c.warnings, "pg_sql": c.pg_sql}
                    for c in rep.auto_converted
                ],
                "gaps": [
                    {"construct": g.construct, "name": g.name,
                     "reason": g.reason, "suggestion": g.suggestion,
                     "original": g.original}
                    for g in rep.gaps
                ],
            }
            Path(path).write_text(_json.dumps(payload, indent=2), encoding="utf-8")
        else:
            lines = [
                "# Migration Gap Report",
                "",
                f"**{rep.summary()}**",
                "",
            ]
            if rep.gaps:
                lines += ["## Gaps requiring review", ""]
                for g in rep.gaps:
                    lines += [
                        f"### `{g.construct}` — {g.name or '(unnamed)'}",
                        f"- **Reason:** {g.reason}",
                        f"- **Suggestion:** {g.suggestion}",
                        "",
                    ]
            Path(path).write_text("\n".join(lines), encoding="utf-8")

        self._status.setText(f"Exported {fmt} report → {path}")

    # ── Style helpers ────────────────────────────────────────────────────────

    def _btn_primary(self) -> str:
        return (
            f"QPushButton{{background:{_CYAN}; color:{_BG}; border:none; "
            f"border-radius:4px; padding:7px 14px; font-weight:bold;}}"
            f"QPushButton:hover{{background:#00b8d9;}}"
        )

    def _btn_secondary(self) -> str:
        return (
            f"QPushButton{{background:{_CARD}; color:{_TEXT}; "
            f"border:1px solid {_BORDER}; border-radius:4px; padding:7px 14px;}}"
            f"QPushButton:hover{{border-color:{_CYAN}; color:{_CYAN};}}"
        )

    def _card_style(self) -> str:
        return f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:8px;}}"

    def _list_style(self) -> str:
        return (
            f"QListWidget{{background:{_BG}; border:1px solid {_BORDER}; "
            f"border-radius:4px; color:{_TEXT}; padding:4px;}}"
            f"QListWidget::item{{padding:6px;}}"
            f"QListWidget::item:selected{{background:{_CYAN}; color:{_BG};}}"
        )

    def _editor_style(self) -> str:
        return (
            f"QPlainTextEdit{{background:{_BG}; border:1px solid {_BORDER}; "
            f"border-radius:4px; color:{_TEXT}; "
            f"font-family: 'Cascadia Code','Consolas','Menlo',monospace; font-size:11px;}}"
        )

    def _stat_card(self, label: str, value: str, accent: str) -> dict:
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; "
            f"border-radius:8px; padding:10px;}}"
        )
        v = QVBoxLayout(frame)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(2)

        val = QLabel(value)
        val.setStyleSheet(f"color:{accent}; font-size:22px; font-weight:bold;")
        v.addWidget(val)

        lbl = QLabel(label)
        lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        v.addWidget(lbl)

        return {"frame": frame, "value": val, "label": lbl}
