import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import _aware, client_ip, get_current_session, get_signed_in_user
from app.errors import AppError, not_found
from app.models import AuthSession, EmailVerification, PasswordReset, User
from app.schemas import (
    ChangePasswordIn,
    EmailCodeIn,
    ForgotPasswordIn,
    LoginIn,
    Message,
    RefreshIn,
    ResetPasswordIn,
    SessionOut,
    SignupIn,
    TokenOut,
    UserOut,
)
from app.security import create_access_token, hash_password, new_opaque_token, rate_limiter, sha256, verify_password
from app.services.notify import audit, notify, send_email

router = APIRouter(prefix="/v1/auth", tags=["Auth"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _issue(db: Session, user: User, request: Request) -> TokenOut:
    refresh = new_opaque_token()
    session = AuthSession(
        user_id=user.id,
        refresh_token_hash=sha256(refresh),
        user_agent=(request.headers.get("user-agent") or "")[:300],
        ip=client_ip(request),
        expires_at=_now() + timedelta(days=get_settings().refresh_token_days),
    )
    db.add(session)
    db.flush()
    access, ttl = create_access_token(user.id, session.id)
    return TokenOut(access_token=access, refresh_token=refresh, expires_in=ttl, session_id=session.id)


CODE_MINUTES = 30


def _code_hash(user_id: str, code: str) -> str:
    return sha256(f"{user_id}:{code}")


def _send_verification(db: Session, user: User) -> None:
    """Issue a fresh code (older ones stop working) and email it."""
    db.execute(update(EmailVerification).where(EmailVerification.user_id == user.id,
                                               EmailVerification.used_at.is_(None)).values(used_at=_now()))
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(EmailVerification(user_id=user.id, code_hash=_code_hash(user.id, code),
                             expires_at=_now() + timedelta(minutes=CODE_MINUTES)))
    db.commit()
    send_email(user.email, "Verify your PaySplit email",
               f"Hi {user.first_name or user.full_name},\n\nWelcome to PaySplit. Your email verification code is:"
               f"\n\n{code}\n\nIt expires in {CODE_MINUTES} minutes. Enter it in the app (POST /v1/auth/email/verify)"
               f". If you didn't create a PaySplit account, ignore this email.\n\n- PaySplit")


@router.post("/signup", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
def signup(body: SignupIn, request: Request, db: Session = Depends(get_db)):
    """Create an account (first name, last name, email, password and confirm password) and start a session.
    A 6-digit code is emailed; everything except verification and profile reads needs it
    (403 `email_unverified`). An email that is already registered gets 409 and nothing changes."""
    rate_limiter.check(f"signup:{client_ip(request)}", limit=10, window_seconds=3600)
    first, last = body.first_name.strip(), body.last_name.strip()
    user = User(email=body.email.lower(), password_hash=hash_password(body.password),
                first_name=first, last_name=last, full_name=f"{first} {last}")
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "email_taken", "An account with this email already exists")
    tokens = _issue(db, user, request)
    audit(db, "auth.signup", user_id=user.id, ip=client_ip(request))
    db.commit()
    _send_verification(db, user)
    return tokens


@router.post("/email/verify", response_model=UserOut)
def verify_email(body: EmailCodeIn, request: Request, user: User = Depends(get_signed_in_user),
                 db: Session = Depends(get_db)):
    """Confirm the email with the 6-digit code. Wrong, expired or used codes don't verify; each code
    allows 5 tries."""
    rate_limiter.check(f"email-verify:{user.id}", limit=10, window_seconds=900)
    if user.email_verified_at is not None:
        return user
    ev = db.scalar(select(EmailVerification).where(EmailVerification.user_id == user.id,
                                                   EmailVerification.used_at.is_(None))
                   .order_by(EmailVerification.created_at.desc()))
    if ev is None or _aware(ev.expires_at) <= _now() or ev.attempts >= 5:
        raise AppError(400, "code_expired", "This code has expired; ask for a new one at POST /v1/auth/email/resend")
    if not secrets.compare_digest(ev.code_hash, _code_hash(user.id, body.code)):
        ev.attempts += 1
        db.commit()
        raise AppError(400, "invalid_code", "That code is not correct", {"attempts_left": max(0, 5 - ev.attempts)})
    ev.used_at = user.email_verified_at = _now()
    audit(db, "auth.email_verified", user_id=user.id, ip=client_ip(request))
    notify(db, user, "account.welcome", "Welcome to PaySplit",
           "Your email is verified. Next: add your country and phone number, then verify your identity to get "
           "your dedicated salary account. You can set up wallets, beneficiaries and draft rules meanwhile.")
    db.commit()
    return user


@router.post("/email/resend", response_model=Message, status_code=status.HTTP_202_ACCEPTED)
def resend_email_code(user: User = Depends(get_signed_in_user), db: Session = Depends(get_db)):
    """Send a new verification code (3 per 15 minutes). The previous code stops working."""
    if user.email_verified_at is not None:
        return Message(message="Your email is already verified")
    rate_limiter.check(f"email-resend:{user.id}", limit=3, window_seconds=900)
    _send_verification(db, user)
    return Message(message="A new code is on its way")


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    rate_limiter.check(f"login:{ip}", limit=20, window_seconds=300)
    rate_limiter.check(f"login:{body.email.lower()}", limit=10, window_seconds=300)
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if not verify_password(body.password, user.password_hash if user else None) or not user.is_active:
        audit(db, "auth.login_failed", user_id=user.id if user else None, ip=ip)
        db.commit()
        raise AppError(401, "invalid_credentials", "Email or password is incorrect")
    agent = (request.headers.get("user-agent") or "")[:300]
    known = db.scalar(select(AuthSession.id).where(AuthSession.user_id == user.id, AuthSession.ip == ip,
                                                   AuthSession.user_agent == agent))
    tokens = _issue(db, user, request)
    audit(db, "auth.login", user_id=user.id, ip=ip, details={"session_id": tokens.session_id})
    if known is None:
        notify(db, user, "security.new_login", "New sign-in to your account",
               f"Your PaySplit account was signed in from a new device or network ({agent[:80] or 'unknown device'}, "
               f"IP {ip}). If this wasn't you, reset your password and sign out other sessions.",
               {"session_id": tokens.session_id})
    db.commit()
    return tokens


@router.post("/refresh", response_model=TokenOut)
def refresh(body: RefreshIn, request: Request, db: Session = Depends(get_db)):
    """Swap a refresh token for a new access token. The refresh token rotates on every use."""
    session = db.scalar(select(AuthSession).where(AuthSession.refresh_token_hash == sha256(body.refresh_token)))
    if session is None or session.revoked_at is not None or _aware(session.expires_at) <= _now():
        raise AppError(401, "invalid_refresh_token", "Refresh token is invalid or expired")
    new_refresh = new_opaque_token()
    session.refresh_token_hash = sha256(new_refresh)
    session.last_used_at = _now()
    access, ttl = create_access_token(session.user_id, session.id)
    db.commit()
    return TokenOut(access_token=access, refresh_token=new_refresh, expires_in=ttl, session_id=session.id)


@router.post("/logout", response_model=Message)
def logout(request: Request, session: AuthSession = Depends(get_current_session), db: Session = Depends(get_db)):
    """Revoke the current session; its access token stops working immediately."""
    s = db.get(AuthSession, session.id)
    s.revoked_at = _now()
    audit(db, "auth.logout", user_id=s.user_id, ip=client_ip(request))
    db.commit()
    return Message(message="Logged out")


@router.get("/sessions", response_model=list[SessionOut])
def list_sessions(session: AuthSession = Depends(get_current_session), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(AuthSession).where(AuthSession.user_id == session.user_id, AuthSession.revoked_at.is_(None))
        .order_by(AuthSession.created_at.desc())
    ).all()
    return [SessionOut.model_validate(r).model_copy(update={"current": r.id == session.id})
            for r in rows if _aware(r.expires_at) > _now()]


@router.delete("/sessions/{session_id}", response_model=Message)
def revoke_session(session_id: str, request: Request, session: AuthSession = Depends(get_current_session),
                   db: Session = Depends(get_db)):
    target = db.get(AuthSession, session_id)
    if target is None or target.user_id != session.user_id:
        raise not_found("Session")
    target.revoked_at = target.revoked_at or _now()
    audit(db, "auth.session_revoked", user_id=session.user_id, target_type="session", target_id=session_id,
          ip=client_ip(request))
    db.commit()
    return Message(message="Session revoked")


@router.post("/password/forgot", response_model=Message, status_code=status.HTTP_202_ACCEPTED)
def forgot_password(body: ForgotPasswordIn, request: Request, db: Session = Depends(get_db)):
    """Email a reset code. Always answers the same way so it can't be used to find accounts."""
    rate_limiter.check(f"forgot:{client_ip(request)}", limit=5, window_seconds=900)
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if user is not None and user.is_active:
        token = new_opaque_token()
        minutes = get_settings().password_reset_minutes
        db.add(PasswordReset(user_id=user.id, token_hash=sha256(token), expires_at=_now() + timedelta(minutes=minutes)))
        audit(db, "auth.password_reset_requested", user_id=user.id, ip=client_ip(request))
        db.commit()
        send_email(user.email, "Reset your PaySplit password",
                   f"Hi {user.full_name},\n\nUse this code to reset your password (valid {minutes} minutes):\n\n"
                   f"{token}\n\nSend it to POST /v1/auth/password/reset. If you didn't ask for this, ignore "
                   f"this email.\n\n- PaySplit")
    return Message(message="If that email has an account, a reset code is on its way")


@router.post("/password/reset", response_model=Message)
def reset_password(body: ResetPasswordIn, request: Request, db: Session = Depends(get_db)):
    rate_limiter.check(f"reset:{client_ip(request)}", limit=10, window_seconds=900)
    pr = db.scalar(select(PasswordReset).where(PasswordReset.token_hash == sha256(body.token)))
    if pr is None or pr.used_at is not None or _aware(pr.expires_at) <= _now():
        raise AppError(400, "invalid_reset_token", "Reset code is invalid or expired")
    user = db.get(User, pr.user_id)
    user.password_hash = hash_password(body.new_password)
    pr.used_at = _now()
    db.execute(update(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
               .values(revoked_at=_now()))
    audit(db, "auth.password_reset", user_id=user.id, ip=client_ip(request))
    db.commit()
    send_email(user.email, "Your PaySplit password was changed",
               "Your password was just reset and all sessions were signed out. If this wasn't you, "
               "contact support immediately.")
    return Message(message="Password updated; sign in again")


@router.post("/password/change", response_model=Message)
def change_password(body: ChangePasswordIn, request: Request, session: AuthSession = Depends(get_current_session),
                    user: User = Depends(get_signed_in_user), db: Session = Depends(get_db)):
    if not verify_password(body.current_password, user.password_hash):
        raise AppError(400, "invalid_credentials", "Current password is incorrect")
    user.password_hash = hash_password(body.new_password)
    db.execute(update(AuthSession).where(AuthSession.user_id == user.id, AuthSession.id != session.id,
                                         AuthSession.revoked_at.is_(None)).values(revoked_at=_now()))
    audit(db, "auth.password_changed", user_id=user.id, ip=client_ip(request))
    db.commit()
    return Message(message="Password changed; other sessions were signed out")


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_signed_in_user)):
    return user
