"""Create the administrators named in ADMIN_BOOTSTRAP at start-up (there is no admin sign-up)."""
import logging

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models import Admin

log = logging.getLogger("paysplit.admins")


def bootstrap_admins() -> None:
    spec = get_settings().admin_bootstrap.strip()
    if not spec:
        return
    with SessionLocal() as db:
        for item in filter(None, (s.strip() for s in spec.split(";"))):
            email, _, pw_hash = item.partition("|")
            email = email.strip().lower()
            if email and not db.scalar(select(Admin).where(Admin.email == email)):
                db.add(Admin(email=email, password_hash=pw_hash.strip() or None))
                log.info("Admin created from ADMIN_BOOTSTRAP")
        db.commit()
