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

## Architecture: ports and adapters

Providers differ by region and change over time, so every third party sits behind a small interface
(`PaymentProvider`, `VerificationProvider` in `app/providers/base.py`). Adapters for HePaid, Dojah and Prembly
map each vendor's responses onto one set of records and statuses (verification `pending | in_review |
approved | rejected`; transfers `pending | success | failed | retrying`). A region router picks the
verification adapter from the user's country. The split engine, ledger and scheduler never import a vendor
module, and a test fails if they do. Swapping HePaid for Paystack, or adding an international KYC provider,
means writing one adapter.

I chose plain Python protocols over a plugin framework: there are two ports and three adapters, and a
dictionary in the registry is all the routing they need.

## Data

**PostgreSQL (Neon, free tier)** in production, **SQLite** for local development and tests.
- A ledger needs real transactions, row locks (`SELECT … FOR UPDATE`) and unique constraints. Those are
  what stop double splits and double payouts. Postgres gives all three.
- Neon is serverless Postgres with a built-in connection pooler, which fits a serverless API, and its free
  tier is enough for this project.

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

The KYC flow talks to a small provider interface, so the provider is a setting (`KYC_PROVIDER`).

**Dojah (sandbox), the provider in use**: Nigerian KYC, suggested in the brief.
- BVN and NIN lookup for tier 1, then a **selfie liveness check** plus a **face match** against the ID
  photo for tier 2. That covers "NIN/BVN + a liveness check".
- Free sandbox with documented test IDs.

**Prembly (formerly IdentityPass), supported alternative**: BVN and NIN lookup, face match and passive
liveness behind one API key. Dojah's sign-up needs a company or school email and manual approval, so I
built Prembly support as a fallback; setting `PREMBLY_API_KEY` (or `KYC_PROVIDER=prembly`) switches to it.

## Authentication and security

- **Built-in auth** (Argon2 + JWT + server-side sessions) rather than an external auth service: email and
  password sign-in, sessions and password reset (the scope's options) stay inside the audited system, logout
  and revocation take effect immediately, and it costs nothing. Password-reset codes and security alerts go
  out through the real ZeptoMail SMTP service. A hosted identity service would add a second user store to
  keep in sync with KYC tiers and the audit log, for little gain at this size.
- **argon2-cffi**: Argon2id, the current recommendation for password hashing.
- **PyJWT**: short-lived access tokens. Each is tied to a session row so logout works immediately.
- **cryptography (Fernet)**: encrypts BVN/NIN at rest.
- **httpx**: HTTP client for HePaid and Dojah with timeouts, so a slow provider can't hang a request.

## Email

**ZeptoMail SMTP** (credentials provided in the brief) through Python's standard `smtplib`, for welcome,
password reset, verification results, split results, failed and retrying transfers, a receipt per payout,
an upcoming-split reminder, a monthly summary and new sign-in alerts. No extra dependency needed.

## Observability

- **Structured JSON logs** (standard `logging` with a small JSON formatter) carry a request id on every line
  and mask emails and account/BVN/NIN numbers, so logs are searchable without leaking personal data.
- **Sentry (free Developer plan)** for error tracking, switched on by `SENTRY_DSN`. Request bodies, headers and
  user data are stripped before anything is sent, since they can hold tokens, ID numbers and selfies.
- `/health` and `/health/ready` (database check) for uptime monitors.

## Hosting and scheduling

**Vercel (free Hobby plan)** hosts the API as a Python serverless function (Vercel detects the FastAPI app in `app/main.py`).
- Free HTTPS, deploys from GitHub on every push, and preview URLs.
- Serverless shaped some decisions. Connections aren't pooled in the process (Neon pools them). Emails
  are sent inline. Any work cut short after a response is resumed by the scheduler, which is safe because
  every step is idempotent.

**Scheduling**: Vercel Cron (daily, the free-plan limit) plus a **GitHub Actions** workflow every 30
minutes. Both call the same protected `/v1/internal/cron` endpoint, which splits confirmed salary not yet split,
retries pending payouts and polls transfers still processing. Running a split twice is harmless by
design, so overlapping triggers are safe.

## Statements and receipts

**fpdf2** for PDF statements and receipts: pure Python with no system libraries, so it runs inside Vercel's
Python function. WeasyPrint or wkhtmltopdf produce nicer layouts, but they need native libraries that
serverless images don't have. CSV statements use the standard `csv` module.

## Admin access

The admin API uses the same building blocks as customer auth (Argon2, JWT, server-side sessions), with its own
table and token type, so a customer token can never reach an admin endpoint. There is no admin sign-up: admins
come from an `ADMIN_BOOTSTRAP` variable that holds only password hashes. A hosted identity service with roles
would suit a larger staff, but would add a second user store for a handful of operators.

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
- **Test salary**: `scripts/send_test_salary.py` credits a collection wallet from the HePaid sandbox balance.
  Monnify's bank simulator, the sandbox behind HePaid, can also send transfers to the account number.
