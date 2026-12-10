"""Email recipient allowlist tests: alerts may ONLY go to gaurangpatel1745@gmail.com."""

from unittest.mock import MagicMock, patch

from src.notifications.email_notifier import EmailNotifier, filter_recipients


def test_filter_recipients_allows_only_owner():
    allowed, dropped = filter_recipients(
        "gaurangpatel1745@gmail.com, dev@deepcognition.ai; ops@paperentry.app, himprabalb@gmail.com,"
        " x@sub.deepcognition.ai, GaurangPatel1745@Gmail.com"
    )
    assert allowed == ["gaurangpatel1745@gmail.com"]
    assert "dev@deepcognition.ai" in dropped
    assert "ops@paperentry.app" in dropped
    assert "himprabalb@gmail.com" in dropped
    assert "x@sub.deepcognition.ai" in dropped


def test_notifier_disabled_when_no_allowlisted_recipient():
    n = EmailNotifier(smtp_host="smtp.gmail.com", smtp_user="a@gmail.com", to_email="dev@deepcognition.ai")
    assert n.enabled is False
    assert n.send_email("s", "b") is False


def test_send_uses_only_allowlisted_envelope_recipients():
    n = EmailNotifier(
        smtp_host="smtp.gmail.com",
        smtp_user="sender@gmail.com",
        smtp_password="pw",
        to_email="gaurangpatel1745@gmail.com, someone@paperentry.app",
    )
    srv = MagicMock()
    with patch("smtplib.SMTP") as smtp_cls:
        smtp_cls.return_value.__enter__.return_value = srv
        assert n.send_email("subj", "body") is True
    _, kwargs = srv.send_message.call_args
    assert kwargs["to_addrs"] == ["gaurangpatel1745@gmail.com"]
    msg = srv.send_message.call_args[0][0]
    assert msg["To"] == "gaurangpatel1745@gmail.com"


def test_send_refuses_if_recipients_tampered():
    n = EmailNotifier(smtp_host="smtp.gmail.com", smtp_user="s@gmail.com", to_email="gaurangpatel1745@gmail.com")
    n.recipients = ["dev@deepcognition.ai"]
    with patch("smtplib.SMTP") as smtp_cls:
        assert n.send_email("subj", "body") is False
        smtp_cls.assert_not_called()
