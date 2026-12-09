"""
EmailSettingsDialog — SMTP configuration dialog for DBMigratePro.

Provides a dark-themed PyQt6 dialog for configuring email notifications:
  - SMTP server settings (host, port, TLS, credentials)
  - Recipient list management
  - Event selection checklist
  - Live "Test Connection" validation
"""
from __future__ import annotations

from typing import Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from loguru import logger

from core.notifier import NotificationConfig, NotificationEvent, Notifier, SMTPConfig


# ── Palette ──────────────────────────────────────────────────────────────────

C_BG     = "#060912"
C_CARD   = "#0d1117"
C_BORDER = "#1e2533"
C_TEXT   = "#c9d1d9"
C_MUTED  = "#8b949e"
C_ACCENT = "#f97316"
C_GREEN  = "#2dba6e"
C_RED    = "#ff4d6a"


# ── Helpers ──────────────────────────────────────────────────────────────────

def _input_style() -> str:
    return (
        f"QLineEdit, QSpinBox, QTextEdit {{"
        f"  background: {C_BG}; color: {C_TEXT}; border: 1px solid {C_BORDER};"
        f"  border-radius: 4px; padding: 6px; font-size: 13px;"
        f"}}"
        f"QLineEdit:focus, QSpinBox:focus, QTextEdit:focus {{"
        f"  border-color: {C_ACCENT};"
        f"}}"
    )


def _button_style(color: str, text_color: str = "#ffffff") -> str:
    return (
        f"QPushButton {{"
        f"  background: {color}; color: {text_color}; border: none;"
        f"  border-radius: 6px; padding: 8px 18px; font-weight: 600;"
        f"  font-size: 13px;"
        f"}}"
        f"QPushButton:hover {{ opacity: 0.85; }}"
        f"QPushButton:disabled {{ background: {C_BORDER}; color: {C_MUTED}; }}"
    )


def _label(text: str, muted: bool = False) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet(f"color: {C_MUTED if muted else C_TEXT}; font-size: 13px;")
    return lbl


# ── Dialog ───────────────────────────────────────────────────────────────────

class EmailSettingsDialog(QDialog):
    """
    Modal dialog for configuring SMTP email notifications.

    Call ``get_config()`` after ``exec()`` returns ``QDialog.Accepted``
    to retrieve the :class:`NotificationConfig`.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Email Notification Settings")
        self.setMinimumSize(520, 640)
        self.setStyleSheet(
            f"QDialog {{ background: {C_BG}; }}"
            f"QFrame {{ background: {C_CARD}; border: 1px solid {C_BORDER};"
            f"  border-radius: 8px; }}"
            f"QCheckBox {{ color: {C_TEXT}; font-size: 13px; spacing: 6px; }}"
            f"QListWidget {{ background: {C_BG}; color: {C_TEXT};"
            f"  border: 1px solid {C_BORDER}; border-radius: 4px;"
            f"  font-size: 13px; }}"
            f"QListWidget::item {{ padding: 4px 6px; }}"
            + _input_style()
        )
        self._build_ui()

    # ── UI construction ──────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(16)

        # Title
        title = QLabel("Email Notification Settings")
        title.setStyleSheet(f"color: {C_ACCENT}; font-size: 18px; font-weight: 700;")
        root.addWidget(title)

        # ── SMTP card ────────────────────────────────────────────────────────
        smtp_card = QFrame()
        smtp_lay = QVBoxLayout(smtp_card)
        smtp_lay.setContentsMargins(16, 14, 16, 14)
        smtp_lay.setSpacing(10)

        smtp_lay.addWidget(_label("SMTP Server"))

        # Host + Port row
        row1 = QHBoxLayout()
        self._host = QLineEdit()
        self._host.setPlaceholderText("smtp.example.com")
        row1.addWidget(self._host, 3)
        self._port = QSpinBox()
        self._port.setRange(1, 65535)
        self._port.setValue(587)
        self._port.setFixedWidth(90)
        row1.addWidget(self._port, 0)
        smtp_lay.addLayout(row1)

        # TLS
        self._use_tls = QCheckBox("Use TLS / STARTTLS")
        self._use_tls.setChecked(True)
        smtp_lay.addWidget(self._use_tls)

        # Username
        smtp_lay.addWidget(_label("Username"))
        self._username = QLineEdit()
        self._username.setPlaceholderText("user@example.com")
        smtp_lay.addWidget(self._username)

        # Password
        smtp_lay.addWidget(_label("Password"))
        self._password = QLineEdit()
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._password.setPlaceholderText("App password or SMTP password")
        smtp_lay.addWidget(self._password)

        # From address
        smtp_lay.addWidget(_label("From Address"))
        self._from_addr = QLineEdit()
        self._from_addr.setPlaceholderText("noreply@example.com")
        smtp_lay.addWidget(self._from_addr)

        # Test button + status
        test_row = QHBoxLayout()
        self._test_btn = QPushButton("Test Connection")
        self._test_btn.setStyleSheet(_button_style(C_ACCENT))
        self._test_btn.clicked.connect(self._on_test)
        test_row.addWidget(self._test_btn)
        self._test_status = QLabel("")
        self._test_status.setStyleSheet(f"color: {C_MUTED}; font-size: 12px;")
        test_row.addWidget(self._test_status, 1)
        smtp_lay.addLayout(test_row)

        root.addWidget(smtp_card)

        # ── Recipients card ──────────────────────────────────────────────────
        recip_card = QFrame()
        recip_lay = QVBoxLayout(recip_card)
        recip_lay.setContentsMargins(16, 14, 16, 14)
        recip_lay.setSpacing(8)
        recip_lay.addWidget(_label("Recipients (one email per line)"))
        self._recipients = QTextEdit()
        self._recipients.setMaximumHeight(80)
        self._recipients.setPlaceholderText("admin@example.com\nops@example.com")
        recip_lay.addWidget(self._recipients)
        root.addWidget(recip_card)

        # ── Events card ──────────────────────────────────────────────────────
        events_card = QFrame()
        events_lay = QVBoxLayout(events_card)
        events_lay.setContentsMargins(16, 14, 16, 14)
        events_lay.setSpacing(8)
        events_lay.addWidget(_label("Enabled Events"))
        self._events_list = QListWidget()
        self._events_list.setMaximumHeight(180)
        for event in NotificationEvent:
            item = QListWidgetItem(event.value.replace("_", " ").title())
            item.setData(Qt.ItemDataRole.UserRole, event)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self._events_list.addItem(item)
        events_lay.addWidget(self._events_list)
        root.addWidget(events_card)

        # ── Buttons ──────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {C_MUTED};"
            f"  border: 1px solid {C_BORDER}; border-radius: 6px;"
            f"  padding: 8px 18px; font-size: 13px; }}"
        )
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QPushButton("Save")
        save_btn.setStyleSheet(_button_style(C_GREEN))
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(save_btn)
        root.addLayout(btn_row)

    # ── Test connection ──────────────────────────────────────────────────────

    def _on_test(self) -> None:
        """Send a test email using the current settings."""
        config = self.get_config()
        if config is None:
            self._test_status.setText("Fill in SMTP fields first")
            self._test_status.setStyleSheet(f"color: {C_RED}; font-size: 12px;")
            return

        self._test_btn.setEnabled(False)
        self._test_status.setText("Connecting...")
        self._test_status.setStyleSheet(f"color: {C_ACCENT}; font-size: 12px;")

        # Force-enable for test
        config.enabled = True
        notifier = Notifier(config)
        ok = notifier.test_connection()

        self._test_btn.setEnabled(True)
        if ok:
            self._test_status.setText("Connection successful")
            self._test_status.setStyleSheet(f"color: {C_GREEN}; font-size: 12px;")
        else:
            self._test_status.setText("Connection failed — check logs")
            self._test_status.setStyleSheet(f"color: {C_RED}; font-size: 12px;")

    # ── Data accessors ───────────────────────────────────────────────────────

    def get_config(self) -> Optional[NotificationConfig]:
        """Build a :class:`NotificationConfig` from the dialog fields.

        Returns *None* if required fields (host) are empty.
        """
        host = self._host.text().strip()
        if not host:
            return None

        smtp = SMTPConfig(
            host=host,
            port=self._port.value(),
            username=self._username.text().strip(),
            password=self._password.text(),
            use_tls=self._use_tls.isChecked(),
            from_address=self._from_addr.text().strip() or self._username.text().strip(),
        )

        recipients = [
            line.strip()
            for line in self._recipients.toPlainText().splitlines()
            if line.strip()
        ]

        enabled_events: list[NotificationEvent] = []
        for i in range(self._events_list.count()):
            item = self._events_list.item(i)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                ev = item.data(Qt.ItemDataRole.UserRole)
                if ev is not None:
                    enabled_events.append(ev)

        return NotificationConfig(
            smtp=smtp,
            recipients=recipients,
            enabled_events=enabled_events,
            enabled=True,
        )

    def set_config(self, config: NotificationConfig) -> None:
        """Populate all dialog fields from an existing config."""
        smtp = config.smtp
        self._host.setText(smtp.host)
        self._port.setValue(smtp.port)
        self._use_tls.setChecked(smtp.use_tls)
        self._username.setText(smtp.username)
        self._password.setText(smtp.password)
        self._from_addr.setText(smtp.from_address)
        self._recipients.setPlainText("\n".join(config.recipients))

        enabled_values = {e.value for e in config.enabled_events}
        for i in range(self._events_list.count()):
            item = self._events_list.item(i)
            if item is not None:
                ev = item.data(Qt.ItemDataRole.UserRole)
                state = (
                    Qt.CheckState.Checked
                    if ev is not None and ev.value in enabled_values
                    else Qt.CheckState.Unchecked
                )
                item.setCheckState(state)
