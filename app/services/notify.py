"""In-app notifications, transactional email and the audit log."""
import logging
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage

from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AuditLog, Notification, User

log = logging.getLogger("paysplit.notify")
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="email")

# Tests replace this to capture emails instead of sending them.
sent_emails: list[dict] | None = None


def _send_now(to: str, subject: str, text: str) -> None:
    s = get_settings()
    if not s.smtp_host or not s.smtp_password:
        log.info("SMTP not configured; email skipped", extra={"subject": subject})
        return
    msg = EmailMessage()
    msg["From"] = s.smtp_from
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    try:
        if s.smtp_port == 465:
            with smtplib.SMTP_SSL(s.smtp_host, 465, context=ssl.create_default_context(), timeout=20) as smtp:
                smtp.login(s.smtp_username, s.smtp_password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(s.smtp_username, s.smtp_password)
                smtp.send_message(msg)
        log.info("Email sent", extra={"subject": subject})
    except Exception:  # email must never break a money flow
        log.exception("Email failed", extra={"subject": subject})


def send_email(to: str, subject: str, text: str) -> None:
    if sent_emails is not None:
        sent_emails.append({"to": to, "subject": subject, "text": text})
        return
    if get_settings().is_serverless:
        _send_now(to, subject, text)  # a background thread would be frozen with the function
    else:
        _pool.submit(_send_now, to, subject, text)


# Optional email topics a user can switch off, and the notices in each. Everything else (welcome, security,
# verification results, failed and reversed transfers) is a mandatory service notice and always emailed.
OPTIONAL_TOPICS = {
    "salary_received": ("Salary received", ("payin.received",)),
    "receipts": ("A receipt for each successful payment", ("payout.receipt",)),
    "split_results": ("Split results, retries and insufficient funds",
                      ("split.completed", "split.finished_with_issues", "split.insufficient_funds",
                       "transfer.retrying")),
    "reminders": ("The day before your expected salary", ("split.upcoming",)),
    "monthly_summary": ("Monthly split summary", ("split.monthly_summary",)),
}
_TOPIC_OF = {kind: topic for topic, (_, kinds) in OPTIONAL_TOPICS.items() for kind in kinds}


def email_wanted(user: User, kind: str) -> bool:
    topic = _TOPIC_OF.get(kind)
    return topic is None or ((user.notification_prefs or {}).get("email") or {}).get(topic, True)


def notify(db: Session, user: User, kind: str, title: str, body: str, data: dict | None = None,
           email: bool = True) -> Notification:
    """Record an in-app notification (always) and email it unless the user switched that optional topic off.
    Preferences never change what happens to money."""
    n = Notification(user_id=user.id, kind=kind, title=title, body=body, data=data)
    db.add(n)
    if email and email_wanted(user, kind):
        send_email(user.email, f"PaySplit: {title}", f"Hi {user.full_name},\n\n{body}\n\n- PaySplit")
    return n


def audit(db: Session, action: str, *, user_id: str | None = None, target_type: str | None = None,
          target_id: str | None = None, ip: str | None = None, details: dict | None = None) -> None:
    db.add(AuditLog(user_id=user_id, action=action, target_type=target_type, target_id=target_id, ip=ip,
                    details=details))


def naira(kobo: int) -> str:
    return f"NGN {kobo / 100:,.2f}"


def receipt_number(payout_id: str) -> str:
    return f"PSR-{payout_id[:8].upper()}"
