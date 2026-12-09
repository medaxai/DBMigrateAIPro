"""
Notifier — SMTP email notification system for DBMigratePro.
Sends emails on configurable migration events using the user's SMTP server.
"""
from __future__ import annotations

import smtplib
import ssl
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from enum import Enum
from typing import Dict, List, Optional

from loguru import logger


# ── Notification events ──────────────────────────────────────────────────────

class NotificationEvent(Enum):
    MIGRATION_STARTED   = "migration_started"
    MIGRATION_COMPLETED = "migration_completed"
    MIGRATION_FAILED    = "migration_failed"
    PROGRESS_25         = "progress_25"
    PROGRESS_50         = "progress_50"
    PROGRESS_75         = "progress_75"
    ISSUE_DETECTED      = "issue_detected"
    ISSUE_CRITICAL      = "issue_critical"
    VALIDATION_PASSED   = "validation_passed"
    VALIDATION_FAILED   = "validation_failed"


# ── Configuration dataclasses ────────────────────────────────────────────────

@dataclass
class SMTPConfig:
    """SMTP server connection settings."""
    host:         str  = ""
    port:         int  = 587
    username:     str  = ""
    password:     str  = ""
    use_tls:      bool = True
    from_address: str  = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> SMTPConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class NotificationConfig:
    """Full notification configuration for a project."""
    smtp:           SMTPConfig                = field(default_factory=SMTPConfig)
    recipients:     List[str]                 = field(default_factory=list)
    enabled_events: List[NotificationEvent]   = field(default_factory=list)
    enabled:        bool                      = False

    def to_dict(self) -> dict:
        return {
            "smtp":           self.smtp.to_dict(),
            "recipients":     self.recipients,
            "enabled_events": [e.value for e in self.enabled_events],
            "enabled":        self.enabled,
        }

    @classmethod
    def from_dict(cls, d: dict) -> NotificationConfig:
        smtp = SMTPConfig.from_dict(d.get("smtp", {}))
        events = []
        for ev in d.get("enabled_events", []):
            try:
                events.append(NotificationEvent(ev))
            except ValueError:
                logger.warning("Unknown notification event '{}', skipping", ev)
        return cls(
            smtp=smtp,
            recipients=d.get("recipients", []),
            enabled_events=events,
            enabled=d.get("enabled", False),
        )


# ── Notifier ─────────────────────────────────────────────────────────────────

class Notifier:
    """
    Sends SMTP email notifications for migration lifecycle events.

    All network errors are caught and logged — the notifier never raises
    exceptions that could interrupt a migration.
    """

    def __init__(self, config: NotificationConfig) -> None:
        self._config = config

    # ── Public API ───────────────────────────────────────────────────────────

    def test_connection(self) -> bool:
        """Send a test email to verify SMTP settings. Returns *True* on success."""
        try:
            subject = "DBMigratePro — Test Connection"
            body = "Your SMTP settings are configured correctly."
            html = self._build_html(subject, body, project_name="")
            self._send(self._config.recipients, subject, html)
            logger.info("SMTP test connection succeeded")
            return True
        except Exception as exc:
            logger.error("SMTP test connection failed: {}", exc)
            return False

    def notify(
        self,
        event: NotificationEvent,
        subject: str,
        body: str,
        project_name: str = "",
    ) -> None:
        """Send notification if *event* is enabled and notifier is active."""
        if not self._config.enabled:
            return
        if event not in self._config.enabled_events:
            return
        if not self._config.recipients:
            logger.debug("Notification skipped — no recipients configured")
            return

        try:
            html = self._build_html(subject, body, project_name)
            self._send(self._config.recipients, subject, html)
            logger.info("Notification sent: {} -> {}", event.value, subject)
        except Exception as exc:
            logger.error("Failed to send notification ({}): {}", event.value, exc)

    # ── Internal ─────────────────────────────────────────────────────────────

    def _send(self, to_list: List[str], subject: str, body_html: str) -> None:
        """Build MIME message and deliver via SMTP."""
        smtp_cfg = self._config.smtp

        msg = MIMEMultipart("alternative")
        msg["From"]    = smtp_cfg.from_address or smtp_cfg.username
        msg["To"]      = ", ".join(to_list)
        msg["Subject"] = subject
        msg.attach(MIMEText(body_html, "html", "utf-8"))

        if smtp_cfg.use_tls and smtp_cfg.port == 465:
            # Implicit TLS (SMTP_SSL)
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(smtp_cfg.host, smtp_cfg.port, context=ctx,
                                  timeout=15) as server:
                if smtp_cfg.username:
                    server.login(smtp_cfg.username, smtp_cfg.password)
                server.sendmail(msg["From"], to_list, msg.as_string())
        else:
            with smtplib.SMTP(smtp_cfg.host, smtp_cfg.port, timeout=15) as server:
                server.ehlo()
                if smtp_cfg.use_tls:
                    ctx = ssl.create_default_context()
                    server.starttls(context=ctx)
                    server.ehlo()
                if smtp_cfg.username:
                    server.login(smtp_cfg.username, smtp_cfg.password)
                server.sendmail(msg["From"], to_list, msg.as_string())

    def _build_html(self, subject: str, body: str, project_name: str) -> str:
        """Return a dark-themed HTML email template."""
        project_line = (
            f'<p style="color:#8b949e;font-size:12px;">Project: {project_name}</p>'
            if project_name else ""
        )
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return f"""\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#060912;font-family:
  -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0"
         style="background:#060912;padding:24px;">
    <tr><td align="center">
      <table width="600" cellpadding="0" cellspacing="0"
             style="background:#0d1117;border:1px solid #1e2533;
                    border-radius:8px;overflow:hidden;">
        <!-- Header -->
        <tr><td style="padding:20px 24px;border-bottom:1px solid #1e2533;">
          <h2 style="margin:0;color:#00d4ff;font-size:18px;">
            DBMigratePro
          </h2>
        </td></tr>
        <!-- Body -->
        <tr><td style="padding:24px;">
          <h3 style="margin:0 0 12px 0;color:#c9d1d9;">{subject}</h3>
          {project_line}
          <div style="color:#c9d1d9;line-height:1.6;white-space:pre-wrap;">{body}</div>
        </td></tr>
        <!-- Footer -->
        <tr><td style="padding:16px 24px;border-top:1px solid #1e2533;">
          <p style="margin:0;color:#8b949e;font-size:11px;">
            Sent by DBMigratePro at {timestamp}
          </p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
