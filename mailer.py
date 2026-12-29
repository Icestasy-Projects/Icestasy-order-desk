"""Plain SMTP mail for the daily Tally export notice. Settings come from environment variables, never the repository:
SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASSWORD, MAIL_FROM (default SMTP_USER), TALLY_MAIL_TO (comma list).
The notice carries counts and a link to the app, never the Tally file itself."""
import os
import smtplib
from email.message import EmailMessage


def recipients() -> list:
    return [a.strip() for a in os.environ.get("TALLY_MAIL_TO", "").split(",") if a.strip()]


def mail_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD") and recipients())


def send_mail(subject: str, body: str) -> str:
    """'sent', 'not configured', or 'failed: <short reason>'. Never raises."""
    if not mail_configured():
        return "not configured"
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = os.environ.get("MAIL_FROM") or os.environ["SMTP_USER"]
        msg["To"] = ", ".join(recipients())
        msg.set_content(body)
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=20) as s:
            s.starttls()
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            s.send_message(msg)
        return "sent"
    except Exception as e:
        return f"failed: {type(e).__name__}"
