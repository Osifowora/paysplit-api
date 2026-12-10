import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app import models  # noqa: F401  (register tables)
from app.config import get_settings
from app.db import Base, engine
from app.errors import install_error_handlers
from app.routers import accounts, auth, kyc, money, profile, rules, webhooks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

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

@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(engine)
    yield


app = FastAPI(title="PaySplit API", version="1.0.0", description=DESCRIPTION, lifespan=lifespan)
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


for r in (auth.router, profile.router, kyc.router, accounts.router, rules.router, money.router, webhooks.router):
    app.include_router(r)


@app.get("/health", tags=["Health"])
def health():
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def root():
    return {"name": "PaySplit API", "docs": "/docs", "openapi": "/openapi.json"}
