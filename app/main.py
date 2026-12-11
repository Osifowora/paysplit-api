from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.db import init_db
from app.services.admins import bootstrap_admins
from app.errors import install_error_handlers
from app.observability import install_request_logging, setup_logging, setup_sentry
from app.routers import accounts, admin, auth, kyc, money, onboarding, overview, profile, rules, webhooks

setup_logging()
setup_sentry()

DESCRIPTION = """
PaySplit routes a user's salary into savings and transfers to other people, by rules the user sets,
every pay cycle.

**Conventions**
- All amounts are **integer kobo** (NGN 1 = 100 kobo). Percentages are **basis points** (1000 = 10%).
- Authenticate with `Authorization: Bearer <access_token>` from `/v1/auth/login` or `/v1/auth/signup`.
  Access tokens last 15 minutes; use `/v1/auth/refresh` with the refresh token (it rotates).
- Errors look like `{"error": {"code": "...", "message": "...", "details": ...}}`.
- `POST /v1/cycles/run` needs an `Idempotency-Key` header; repeating it never runs a second split.

**Flow**: sign up → verify BVN/NIN (`/v1/kyc/identity`, opens the collection account) → add beneficiaries and
savings wallets → create rules → salary arrives in the collection account → the split runs automatically
(on credit and/or on your pay day) or on demand.
"""

# Create tables at import: serverless platforms don't reliably run ASGI lifespan events.
init_db()
bootstrap_admins()

app = FastAPI(title="PaySplit API", version="1.0.0", description=DESCRIPTION)
install_error_handlers(app)

origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"],
                   allow_credentials=False)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith("/v1/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


install_request_logging(app)  # added last, so it wraps everything and sees every response


for r in (auth.router, onboarding.router, profile.router, overview.router, kyc.router, accounts.router, rules.router, money.router,
          webhooks.router, admin.router):
    app.include_router(r)


@app.get("/health", tags=["Health"])
def health():
    """Liveness: the process is up."""
    return {"status": "ok"}


@app.get("/health/ready", tags=["Health"])
def ready():
    """Readiness: the database answers. 503 if it doesn't."""
    from sqlalchemy import text

    from app.db import engine
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "down"})
    return {"status": "ok", "database": "ok"}


@app.get("/", include_in_schema=False)
def root():
    """Send visitors of the bare URL to the interactive API docs."""
    return RedirectResponse("/docs", status_code=307)
