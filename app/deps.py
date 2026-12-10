from datetime import datetime, timezone

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import AppError
from app.models import AuthSession, User
from app.security import decode_access_token

bearer = HTTPBearer(auto_error=False, description="Access token from /v1/auth/login")


def client_ip(request: Request) -> str | None:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else None


def get_current_session(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> AuthSession:
    if creds is None:
        raise AppError(401, "unauthorized", "Missing bearer token")
    payload = decode_access_token(creds.credentials)
    session = db.get(AuthSession, payload.get("sid"))
    now = datetime.now(timezone.utc)
    if (
        session is None
        or session.user_id != payload.get("sub")
        or session.revoked_at is not None
        or _aware(session.expires_at) <= now
    ):
        raise AppError(401, "session_revoked", "Session is no longer valid")
    return session


def get_current_user(
    session: AuthSession = Depends(get_current_session), db: Session = Depends(get_db)
) -> User:
    user = db.get(User, session.user_id)
    if user is None or not user.is_active:
        raise AppError(401, "unauthorized", "Account is not active")
    return user


def _aware(dt: datetime) -> datetime:
    # SQLite drops tzinfo; values are always stored as UTC.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
