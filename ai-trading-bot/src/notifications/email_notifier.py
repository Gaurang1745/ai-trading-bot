"""
SMTP Email Notifier.
Used primarily for Antigravity quota alerts (<25% / <10% / exhausted),
auth expiry alerts, and critical operational notifications.
"""

import logging
import os
import smtplib
from email.message import EmailMessage

logger = logging.getLogger(__name__)

# Hard recipient allowlist (code-level, cannot be overridden via .env / config).
# Alerts may ONLY ever go to these addresses.
ALLOWED_RECIPIENTS = frozenset({"gaurangpatel1745@gmail.com"})
# Explicitly blocked domains (defence in depth, even if added to the allowlist by mistake).
BLOCKED_DOMAINS = ("deepcognition.ai", "paperentry.app")


def filter_recipients(raw: str) -> tuple[list[str], list[str]]:
    """Split a comma/semicolon separated recipient string into (allowed, dropped)."""
    allowed: list[str] = []
    dropped: list[str] = []
    for part in (raw or "").replace(";", ",").split(","):
        addr = part.strip().lower()
        if not addr:
            continue
        domain = addr.rsplit("@", 1)[-1]
        blocked = any(domain == d or domain.endswith("." + d) for d in BLOCKED_DOMAINS)
        if addr in ALLOWED_RECIPIENTS and not blocked and addr not in allowed:
            allowed.append(addr)
        else:
            dropped.append(addr)
    return allowed, dropped


class EmailNotifier:
    """Sends plain-text email alerts via SMTP (STARTTLS or SSL)."""

    def __init__(
        self,
        smtp_host: str = "",
        smtp_port: int = 587,
        smtp_user: str = "",
        smtp_password: str = "",
        from_email: str = "",
        to_email: str = "",
        use_tls: bool = True,
        subject_prefix: str = "",
    ):
        self.smtp_host = smtp_host
        self.smtp_port = int(smtp_port or 587)
        self.smtp_user = smtp_user
        self.smtp_password = smtp_password
        self.from_email = from_email or smtp_user
        self.subject_prefix = (subject_prefix or "").strip()
        allowed, dropped = filter_recipients(to_email)
        if dropped:
            logger.warning(f"EmailNotifier: dropping non-allowlisted recipient(s): {dropped}")
        self.recipients = allowed
        self.to_email = ", ".join(allowed)
        self.use_tls = use_tls
        self.enabled = bool(self.smtp_host and self.recipients and self.from_email)

        if not self.enabled:
            logger.info("EmailNotifier disabled (missing SMTP_HOST / no allowlisted ALERT_EMAIL_TO)")

    def send_email(self, subject: str, body: str) -> bool:
        """Send an email alert. Returns True on success, False otherwise."""
        if not self.enabled:
            logger.info(f"[Email disabled] {subject} | {body[:180]}")
            return False

        # Re-check allowlist at send time (defence in depth)
        recipients, dropped = filter_recipients(", ".join(self.recipients))
        if dropped or not recipients:
            logger.error(f"Refusing to send '{subject}': non-allowlisted recipients {dropped}")
            return False

        final_subject = subject
        if self.subject_prefix and not subject.startswith(self.subject_prefix):
            final_subject = f"{self.subject_prefix} {subject}"

        msg = EmailMessage()
        msg["Subject"] = final_subject
        msg["From"] = self.from_email
        msg["To"] = ", ".join(recipients)
        msg.set_content(body)

        try:
            if self.smtp_port == 465:
                with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=15) as srv:
                    if self.smtp_user and self.smtp_password:
                        srv.login(self.smtp_user, self.smtp_password)
                    srv.send_message(msg, to_addrs=recipients)
            else:
                with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=15) as srv:
                    if self.use_tls:
                        srv.starttls()
                    if self.smtp_user and self.smtp_password:
                        srv.login(self.smtp_user, self.smtp_password)
                    srv.send_message(msg, to_addrs=recipients)
            logger.info(f"Email alert sent to {self.to_email}: {subject}")
            return True
        except Exception as e:
            logger.error(f"Failed to send email alert '{subject}': {e}")
            return False


def create_email_notifier(config: dict) -> EmailNotifier:
    """Factory that reads email config with ${ENV_VAR} fallback."""
    email_cfg = config.get("email", {})

    def _resolve(val, env_key: str, default: str = "") -> str:
        s = str(val) if val is not None else ""
        if s.startswith("${") and s.endswith("}"):
            return os.environ.get(s[2:-1], default)
        return s or os.environ.get(env_key, default)

    host = _resolve(email_cfg.get("smtp_host"), "SMTP_HOST")
    port_raw = _resolve(email_cfg.get("smtp_port"), "SMTP_PORT", "587")
    try:
        port = int(port_raw)
    except ValueError:
        port = 587
    user = _resolve(email_cfg.get("smtp_user"), "SMTP_USER")
    password = _resolve(email_cfg.get("smtp_password"), "SMTP_PASSWORD")
    from_addr = _resolve(email_cfg.get("from_email"), "ALERT_EMAIL_FROM", user)
    to_addr = _resolve(email_cfg.get("to_email"), "ALERT_EMAIL_TO")
    use_tls = bool(email_cfg.get("use_tls", True))

    subject_prefix = str(
        config.get("experiment", {}).get("email_tag")
        or email_cfg.get("subject_prefix")
        or ""
    ).strip()

    return EmailNotifier(
        smtp_host=host,
        smtp_port=port,
        smtp_user=user,
        smtp_password=password,
        from_email=from_addr,
        to_email=to_addr,
        use_tls=use_tls,
        subject_prefix=subject_prefix,
    )
