"""
DBMigratePro — Digital Clean Design System.

Centralized theme module. Sharp lines, high contrast, minimal noise.
A precise, clean, technical look — like Linear, Vercel, or modern dev tools.

Usage:
    from ui.theme import T, S, apply_theme
    apply_theme(app)
    widget.setStyleSheet(S.card())
    label.setStyleSheet(f"color:{T.TEXT}; font-size:12px;")
"""
from __future__ import annotations


# ═══════════════════════════════════════════════════════════════════════════════
# COLOR TOKENS
# ═══════════════════════════════════════════════════════════════════════════════

class T:
    """Theme tokens — single source of truth for all colors."""

    # ── Backgrounds (layered surfaces — migration-builder palette) ───
    BG_DEEP      = "#0a0e17"      # Window
    BG_BASE      = "#0b0f1a"      # Default surface
    BG_RAISED    = "#111827"      # Cards / panels
    BG_OVERLAY   = "#1a2336"      # Hover / popups
    BG_INPUT     = "#0c1220"      # Input fields
    BG_INPUT_HOV = "#11182a"      # Input hover
    BG_HEADER    = "#0b0f1a"      # Top bar / nav

    # ── Borders (subtle, sharp) ──────────────────────────────────
    LINE         = "#222c42"      # Default 1px border
    LINE_STRONG  = "#2a3550"      # Stronger divider
    LINE_FOCUS   = "#f97316"      # Focus / active (brand orange)

    # ── Text hierarchy ───────────────────────────────────────────
    TEXT         = "#e5ebf5"      # Primary
    TEXT_SEC     = "#c2cadb"      # Secondary
    TEXT_MUTED   = "#67718d"      # Muted / labels
    TEXT_DIM     = "#3d4660"      # Very dim / placeholder

    # ── Accent (brand orange) ────────────────────────────────────
    ACCENT       = "#f97316"      # Brand orange — primary actions, selection
    ACCENT_HI    = "#fb8540"      # Lighter orange (gradient top / hover)
    ACCENT_DIM   = "#ea5a0c"      # Darker orange (pressed)
    ACCENT_SOFT  = "#f9731622"    # Soft tint for selected states

    # ── Secondary accents ────────────────────────────────────────
    CYAN         = "#22d3ee"      # Secondary highlight (info / links)
    BLUE         = "#3da9fc"      # Awaiting / in-progress states

    # ── Semantic ─────────────────────────────────────────────────
    GREEN        = "#2dd4a7"      # Ready / verified / connected
    GREEN_DIM    = "#2dd4a722"
    RED          = "#ff5570"
    RED_DIM      = "#ff557022"
    AMBER        = "#ffb547"
    AMBER_DIM    = "#ffb54722"
    PURPLE       = "#a78bfa"

    # ── Fonts ────────────────────────────────────────────────────
    FONT_UI      = "'Inter', 'Segoe UI', 'SF Pro Display', sans-serif"
    FONT_MONO    = "'JetBrains Mono', 'SF Mono', 'Consolas', monospace"

    # ── Sizing (softer, matches the prototype) ───────────────────
    RADIUS       = "8px"
    RADIUS_SM    = "6px"
    RADIUS_LG    = "12px"


# ═══════════════════════════════════════════════════════════════════════════════
# STYLESHEET BUILDERS
# ═══════════════════════════════════════════════════════════════════════════════

class S:
    """Stylesheet snippets for components."""

    @staticmethod
    def card() -> str:
        return (
            f"background:{T.BG_RAISED}; "
            f"border:1px solid {T.LINE}; "
            f"border-radius:{T.RADIUS};"
        )

    @staticmethod
    def panel() -> str:
        return (
            f"background:{T.BG_BASE}; "
            f"border:1px solid {T.LINE};"
        )

    @staticmethod
    def header_bar() -> str:
        return (
            f"background:{T.BG_HEADER}; "
            f"border-bottom:1px solid {T.LINE_STRONG};"
        )

    @staticmethod
    def button_default() -> str:
        return f"""
            QPushButton {{
                background:{T.BG_RAISED};
                color:{T.TEXT_SEC};
                border:1px solid {T.LINE};
                border-radius:{T.RADIUS};
                padding:6px 14px;
                font-size:11px;
                font-weight:500;
            }}
            QPushButton:hover {{
                background:{T.BG_OVERLAY};
                color:{T.TEXT};
                border-color:{T.LINE_STRONG};
            }}
            QPushButton:pressed {{
                background:{T.BG_BASE};
            }}
            QPushButton:disabled {{
                color:{T.TEXT_DIM};
                background:{T.BG_BASE};
                border-color:{T.LINE};
            }}
        """

    @staticmethod
    def button_accent() -> str:
        return f"""
            QPushButton {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                            stop:0 {T.ACCENT_HI}, stop:1 {T.ACCENT});
                color:#ffffff;
                border:none;
                border-radius:{T.RADIUS};
                padding:8px 16px;
                font-size:12px;
                font-weight:700;
            }}
            QPushButton:hover {{
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                            stop:0 {T.ACCENT_HI}, stop:1 {T.ACCENT_HI});
            }}
            QPushButton:pressed {{
                background:{T.ACCENT_DIM};
            }}
            QPushButton:disabled {{
                background:{T.BG_RAISED};
                color:{T.TEXT_DIM};
            }}
        """

    @staticmethod
    def brand_logo() -> str:
        """The orange gradient tile behind the brand mark (chevron »)."""
        return f"""
            background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                        stop:0 {T.ACCENT_HI}, stop:1 {T.ACCENT_DIM});
            color:#ffffff;
            border-radius:{T.RADIUS_SM};
            font-weight:800;
        """

    @staticmethod
    def nav_button() -> str:
        """Left/top nav pill — muted by default, brand-accented when checked."""
        return f"""
            QPushButton {{
                background:transparent;
                color:{T.TEXT_SEC};
                border:none;
                border-left:2px solid transparent;
                border-radius:{T.RADIUS_SM};
                padding:6px 12px;
                font-size:12px;
                text-align:left;
            }}
            QPushButton:hover {{
                background:{T.BG_OVERLAY};
                color:{T.TEXT};
            }}
            QPushButton:checked {{
                background:{T.ACCENT_SOFT};
                color:{T.ACCENT_HI};
                border-left:2px solid {T.ACCENT};
                font-weight:600;
            }}
        """

    @staticmethod
    def input_field() -> str:
        return f"""
            QLineEdit, QSpinBox, QComboBox {{
                background:{T.BG_INPUT};
                color:{T.TEXT};
                border:1px solid {T.LINE};
                border-radius:{T.RADIUS_SM};
                padding:6px 10px;
                font-size:11px;
                selection-background-color:{T.ACCENT_SOFT};
                selection-color:{T.TEXT};
            }}
            QLineEdit:hover, QSpinBox:hover, QComboBox:hover {{
                background:{T.BG_INPUT_HOV};
            }}
            QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{
                border:1px solid {T.LINE_FOCUS};
            }}
            QLineEdit::placeholder {{
                color:{T.TEXT_DIM};
            }}
        """

    @staticmethod
    def tab_widget() -> str:
        return f"""
            QTabWidget::pane {{
                background:{T.BG_BASE};
                border:1px solid {T.LINE};
                border-top:none;
            }}
            QTabBar::tab {{
                background:transparent;
                color:{T.TEXT_MUTED};
                padding:8px 14px;
                font-size:10px;
                font-weight:600;
                letter-spacing:0.04em;
                border:none;
                border-bottom:2px solid transparent;
                margin-right:0;
            }}
            QTabBar::tab:selected {{
                color:{T.ACCENT};
                border-bottom:2px solid {T.ACCENT};
            }}
            QTabBar::tab:hover {{
                color:{T.TEXT};
            }}
            QTabBar {{
                background:{T.BG_HEADER};
                border-bottom:1px solid {T.LINE};
            }}
        """

    @staticmethod
    def table() -> str:
        return f"""
            QTableWidget {{
                background:{T.BG_BASE};
                color:{T.TEXT};
                border:1px solid {T.LINE};
                border-radius:{T.RADIUS_SM};
                gridline-color:{T.LINE};
                font-size:11px;
                selection-background-color:{T.ACCENT_SOFT};
                selection-color:{T.TEXT};
            }}
            QTableWidget::item {{
                padding:6px 8px;
                border:none;
            }}
            QTableWidget::item:alternate {{
                background:{T.BG_RAISED};
            }}
            QHeaderView::section {{
                background:{T.BG_HEADER};
                color:{T.TEXT_MUTED};
                padding:8px 10px;
                border:none;
                border-bottom:1px solid {T.LINE_STRONG};
                font-size:10px;
                font-weight:600;
                letter-spacing:0.04em;
            }}
            QHeaderView::section:hover {{
                color:{T.TEXT};
            }}
        """

    @staticmethod
    def progress_bar() -> str:
        return f"""
            QProgressBar {{
                background:{T.BG_INPUT};
                border:none;
                border-radius:2px;
                height:4px;
                text-align:center;
                color:transparent;
            }}
            QProgressBar::chunk {{
                background:{T.ACCENT};
                border-radius:2px;
            }}
        """

    @staticmethod
    def text_edit_log() -> str:
        return f"""
            QTextEdit {{
                background:{T.BG_INPUT};
                color:{T.TEXT_SEC};
                border:1px solid {T.LINE};
                border-radius:{T.RADIUS_SM};
                padding:10px;
                font-family:{T.FONT_MONO};
                font-size:11px;
                selection-background-color:{T.ACCENT_SOFT};
            }}
        """

    @staticmethod
    def group_box() -> str:
        return f"""
            QGroupBox {{
                background:{T.BG_RAISED};
                border:1px solid {T.LINE};
                border-radius:{T.RADIUS};
                margin-top:14px;
                padding-top:18px;
                font-size:11px;
                color:{T.TEXT_MUTED};
                font-weight:600;
            }}
            QGroupBox::title {{
                subcontrol-origin:margin;
                subcontrol-position:top left;
                left:12px;
                padding:0 6px;
                color:{T.TEXT_MUTED};
                background:{T.BG_BASE};
                letter-spacing:0.04em;
            }}
        """

    @staticmethod
    def list_widget() -> str:
        return f"""
            QListWidget {{
                background:{T.BG_INPUT};
                color:{T.TEXT};
                border:1px solid {T.LINE};
                border-radius:{T.RADIUS_SM};
                outline:none;
                font-size:11px;
            }}
            QListWidget::item {{
                padding:6px 10px;
                border-bottom:1px solid {T.BG_RAISED};
                color:{T.TEXT_SEC};
            }}
            QListWidget::item:hover {{
                background:{T.BG_OVERLAY};
                color:{T.TEXT};
            }}
            QListWidget::item:selected {{
                background:{T.ACCENT_SOFT};
                color:{T.ACCENT};
                border-left:2px solid {T.ACCENT};
            }}
        """

    @staticmethod
    def scrollbars() -> str:
        return f"""
            QScrollBar:vertical {{
                background:transparent;
                width:8px;
                margin:0;
            }}
            QScrollBar::handle:vertical {{
                background:{T.LINE_STRONG};
                border-radius:4px;
                min-height:30px;
            }}
            QScrollBar::handle:vertical:hover {{
                background:{T.TEXT_DIM};
            }}
            QScrollBar:horizontal {{
                background:transparent;
                height:8px;
                margin:0;
            }}
            QScrollBar::handle:horizontal {{
                background:{T.LINE_STRONG};
                border-radius:4px;
                min-width:30px;
            }}
            QScrollBar::add-line, QScrollBar::sub-line {{
                background:transparent;
                border:none;
                width:0; height:0;
            }}
            QScrollBar::add-page, QScrollBar::sub-page {{
                background:transparent;
            }}
        """


# ═══════════════════════════════════════════════════════════════════════════════
# GLOBAL APPLICATION STYLESHEET
# ═══════════════════════════════════════════════════════════════════════════════

#: Tick drawn inside a checked box (a plain fill read as "a blue square",
#: not as "checked"). Forward slashes: Qt stylesheet urls are not Windows paths.
from pathlib import Path as _Path

_CHECK_SVG = (_Path(__file__).resolve().parent.parent / "assets" / "icons" / "check.svg").as_posix()


def global_stylesheet() -> str:
    """Master QSS string applied to the QApplication."""
    return f"""
    /* Base typography */
    QWidget {{
        font-family: {T.FONT_UI};
        font-size: 11px;
        color: {T.TEXT};
    }}
    QMainWindow, QDialog {{
        background: {T.BG_DEEP};
    }}

    /* Tooltips */
    QToolTip {{
        background: {T.BG_OVERLAY};
        color: {T.TEXT};
        border: 1px solid {T.LINE_STRONG};
        border-radius: {T.RADIUS_SM};
        padding: 6px 10px;
        font-size: 11px;
    }}

    {S.button_default()}
    {S.input_field()}
    {S.tab_widget()}
    {S.table()}
    {S.progress_bar()}
    {S.text_edit_log()}
    {S.group_box()}
    {S.list_widget()}
    {S.scrollbars()}

    /* Splitters */
    QSplitter::handle {{
        background: {T.LINE};
    }}
    QSplitter::handle:hover {{
        background: {T.ACCENT};
    }}
    QSplitter::handle:horizontal {{ width: 1px; }}
    QSplitter::handle:vertical   {{ height: 1px; }}

    /* Menus */
    QMenu {{
        background: {T.BG_OVERLAY};
        color: {T.TEXT};
        border: 1px solid {T.LINE_STRONG};
        border-radius: {T.RADIUS_SM};
        padding: 4px;
    }}
    QMenu::item {{
        padding: 6px 22px;
        border-radius: 3px;
    }}
    QMenu::item:selected {{
        background: {T.ACCENT_SOFT};
        color: {T.ACCENT};
    }}
    QMenu::separator {{
        height: 1px;
        background: {T.LINE};
        margin: 4px 6px;
    }}

    /* Status bar */
    QStatusBar {{
        background: {T.BG_HEADER};
        color: {T.TEXT_MUTED};
        border-top: 1px solid {T.LINE};
        font-size: 11px;
    }}
    QStatusBar::item {{ border: none; }}

    /* Checkboxes (clean) */
    QCheckBox {{
        color: {T.TEXT_SEC};
        spacing: 6px;
    }}
    QCheckBox::indicator {{
        width: 14px; height: 14px;
        border: 1px solid {T.LINE_STRONG};
        border-radius: 3px;
        background: {T.BG_INPUT};
    }}
    QCheckBox::indicator:hover {{
        border-color: {T.ACCENT};
    }}
    QCheckBox::indicator:checked {{
        background: {T.ACCENT};
        border-color: {T.ACCENT};
        image: url({_CHECK_SVG});
    }}
    QCheckBox::indicator:checked:disabled {{
        background: {T.LINE_STRONG};
        border-color: {T.LINE_STRONG};
    }}
    """


def apply_theme(app) -> None:
    """Apply the digital theme to a QApplication instance."""
    from PyQt6.QtGui import QPalette, QColor

    app.setStyle("Fusion")

    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window,          QColor(T.BG_DEEP))
    pal.setColor(QPalette.ColorRole.WindowText,      QColor(T.TEXT))
    pal.setColor(QPalette.ColorRole.Base,            QColor(T.BG_BASE))
    pal.setColor(QPalette.ColorRole.AlternateBase,   QColor(T.BG_RAISED))
    pal.setColor(QPalette.ColorRole.Text,            QColor(T.TEXT))
    pal.setColor(QPalette.ColorRole.BrightText,      QColor(T.ACCENT))
    pal.setColor(QPalette.ColorRole.Button,          QColor(T.BG_RAISED))
    pal.setColor(QPalette.ColorRole.ButtonText,      QColor(T.TEXT_SEC))
    pal.setColor(QPalette.ColorRole.Highlight,       QColor(T.ACCENT))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(T.BG_DEEP))
    pal.setColor(QPalette.ColorRole.Link,            QColor(T.ACCENT))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(T.TEXT_DIM))
    pal.setColor(QPalette.ColorRole.ToolTipBase,     QColor(T.BG_OVERLAY))
    pal.setColor(QPalette.ColorRole.ToolTipText,     QColor(T.TEXT))

    app.setPalette(pal)
    app.setStyleSheet(global_stylesheet())
