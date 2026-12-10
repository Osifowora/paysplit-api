# Tool choices

What PaySplit is built with, and why. The guiding constraints were: money must be exact and auditable,
every integration must be a real sandbox, everything must be free, and it all had to ship in three days.

## Language and framework

**Python 3.12 + FastAPI**
- FastAPI generates the **OpenAPI specification** from the code itself, so the spec the frontend and mobile
  teams read can't drift from what the API does. `/docs` gives them an interactive console.
- **Pydantic v2** validates every request (account numbers, BVN format, rule shapes, amounts > 0) before
  any logic runs, and its errors map to one consistent error format.
- Python's integers are arbitrary-precision, which suits integer-kobo money arithmetic.
- It's the language I'm most productive in, which mattered in a three-day timebox.

Considered: Django REST Framework (heavier and slower to set up for an API-only service) and Node/NestJS
(equally capable, but less familiar to me).

## Data

**PostgreSQL (Supabase, free tier)** in production, **SQLite** for local development and tests.
- A ledger needs real transactions, row locks (`SELECT … FOR UPDATE`) and unique constraints. Those are
  what stop double splits and double payouts. Postgres gives all three.
- Supabase hosts plain Postgres with a built-in connection pooler (Supavisor), which a serverless API
  needs, plus a dashboard to inspect the ledger tables. Its free tier is enough for this project. We use
  only the database, through the standard Postgres protocol, so the app isn't tied to Supabase.

**SQLAlchemy 2.0** as the ORM: explicit transactions and savepoints, `with_for_update()` for locking, and
the same models work on SQLite (tests) and Postgres (production).

## Payments

**HePaid (test mode)**: the gateway the brief provides.
- **Wallets with their own bank account** are exactly the "dedicated collection account" the brief asks
  for. Salary lands in the user's wallet, and payouts are funded **from that wallet** (`sourceWallet`), so
  provider balances mirror our ledger per user.
- First-class **idempotency keys** and unique references make "never pay a beneficiary twice" enforceable
  end to end.
- **Signed webhooks** for credits and transfer outcomes, plus lookup endpoints we use for polling when
  webhooks are delayed.
- Savings are separate HePaid wallets, credited wallet-to-wallet (instant, no fee).

## Identity verification (KYC)

**Dojah (sandbox)**: Nigerian KYC, suggested in the brief.
- BVN and NIN lookup for tier 1, then a **selfie liveness check** plus a **face match** against the ID
  photo for tier 2. That covers "NIN/BVN + a liveness check".
- Free sandbox with documented test IDs.

## Authentication and security

- **Built-in auth** (Argon2 + JWT + server-side sessions) rather than an external auth service: it keeps
  sign-up, sessions, revocation and password reset inside the audited system, and costs nothing.
- **argon2-cffi**: Argon2id, the current recommendation for password hashing.
- **PyJWT**: short-lived access tokens. Each is tied to a session row so logout works immediately.
- **cryptography (Fernet)**: encrypts BVN/NIN at rest.
- **httpx**: HTTP client for HePaid and Dojah with timeouts, so a slow provider can't hang a request.

## Email

**ZeptoMail SMTP** (credentials provided in the brief) through Python's standard `smtplib`, for welcome,
password reset, KYC results, completed splits and failed or reversed transfers. No extra dependency needed.

## Hosting and scheduling

**Vercel (free Hobby plan)** hosts the API as a Python serverless function (`api/index.py`).
- Free HTTPS, deploys from GitHub on every push, and preview URLs.
- Serverless shaped some decisions. Connections aren't pooled in the process (Supabase's pooler does). Emails
  are sent inline. Any work cut short after a response is resumed by the scheduler, which is safe because
  every step is idempotent.

**Scheduling**: Vercel Cron (daily, the free-plan limit) plus a **GitHub Actions** workflow every 30
minutes. Both call the same protected `/v1/internal/cron` endpoint, which runs due pay-day splits,
retries pending payouts and polls transfers still processing. Running a split twice is harmless by
design, so overlapping triggers are safe.

## Testing and quality

- **pytest** with FastAPI's `TestClient`: unit tests for the split engine (including a conservation
  property over many amounts) and end-to-end tests that drive the whole API against in-memory HePaid and
  Dojah fakes. The fakes honour references the way the real provider does. Every money test asserts that
  the ledger balances.
- A **sandbox smoke script** (`scripts/hepaid_smoke.py`) checks assumptions against the real HePaid test
  environment. It is how I found that test mode can't do bank-name lookups and that HePaid allows one
  wallet per customer.
- **GitHub Actions** runs the tests on every push.

## Developer tools

- **Git and GitHub** for version control and CI.
- **Postman**: a collection generated from the OpenAPI spec (`docs/paysplit.postman_collection.json`).
- **Monnify bank simulator**: the sandbox behind HePaid, used to send test salary into collection accounts.
