# PaySplit API

PaySplit routes a user's incoming salary into savings and transfers to other people, following rules the
user sets, automatically every pay cycle. This repository is the backend: a documented REST API and the
engine behind it (identity verification, the split engine, the money ledger, scheduling and payments).

- **Live API:** https://paysplit-api-eight.vercel.app (interactive docs at [/docs](https://paysplit-api-eight.vercel.app/docs), spec at [/openapi.json](https://paysplit-api-eight.vercel.app/openapi.json))
- **OpenAPI spec:** [docs/openapi.json](docs/openapi.json)
- **Postman collection:** [docs/paysplit.postman_collection.json](docs/paysplit.postman_collection.json)
- **curl walkthrough:** [docs/api-examples.md](docs/api-examples.md)
- **Tool choices:** [docs/tool-choices.md](docs/tool-choices.md)

## How it works

```
 employer ──salary──▶ Collection account (HePaid wallet, one per user)
                          │  webhook / poll → PayIn → ledger
                          ▼
                    Split engine (rules, priority order)
             ┌────────────┼──────────────────┐
             ▼            ▼                  ▼
   bank transfer    bank transfer     wallet-to-wallet credit
   (beneficiary)    (beneficiary)     (savings wallet at HePaid)
```

1. **Sign up** and **verify identity** (BVN or NIN via Prembly or Dojah). Passing opens a dedicated **collection
   account**: a HePaid wallet with its own NUBAN (Wema Bank in test mode), linked to the user's BVN/NIN.
2. The user adds **beneficiaries** (bank accounts), **savings wallets** (also HePaid wallets) and **split
   rules**: a fixed amount or a percentage, sent to a beneficiary or a wallet, in priority order.
3. Salary arrives in the collection account. HePaid notifies us (signed webhook, or polling as a fallback),
   and we record a **pay-in**.
4. The **split** runs automatically on the credit and/or on the user's pay day, or on demand. Payouts are
   funded **from the collection account itself**: transfers use it as `sourceWallet`, and savings are moved
   wallet-to-wallet. The user's external bank account is never debited.
5. Every movement is written to a **double-entry ledger**; users get balances, history, receipts, CSV
   statements, in-app notifications and emails.

## Design decisions

### Money is exact
- All amounts are **integer kobo** (`BIGINT`); percentages are **basis points** (1000 = 10%). No floats.
- Percentages are taken from the whole income and **rounded down**; leftover kobo stay in the collection
  account as the remainder. The engine asserts `allocated + remainder == income` for every split.
- Rules run in **priority order**. A rule that no longer fits in what is left is **skipped whole** (never
  paid partially) and recorded with a reason; later, smaller rules still run.
- Rule sets are validated when saved: percentages can't exceed 100%, and if the user set an expected
  income, the rules can't need more than it.

### A ledger you can audit
- Each movement is a `JournalEntry` whose `LedgerLine`s **sum to zero**. Entries are append-only;
  corrections are new entries. The sum of every line in the system is always 0 (tested).
- Accounts per user: `collection`, `in_transit` (sent, awaiting the bank) and one `savings` account per
  wallet, plus system accounts `external` (outside world) and `fees`.
- A payout first **reserves** its amount (collection → in transit). The provider's answer then
  **settles** it (in transit → external or savings) or **releases** it back (failed). Reversals and fees
  get their own entries. Balances are locked (`SELECT … FOR UPDATE`) while posting.
- `GET /v1/collection-account/reconcile` compares our ledger with the balance HePaid holds.

### Never pay twice, never split twice
- **Automatic splits:** at most one per user per month (`UNIQUE(user_id, period_key)`). Pay-ins are claimed
  under a row lock, so the same income can't be split twice even if a webhook and the scheduler race.
- **Manual splits** require an `Idempotency-Key` header; repeating the request returns the same cycle.
- **Payouts:** each has a deterministic reference `ps.<cycle>.<rule>` that is also HePaid's
  `Idempotency-Key`. A retry replays the original request at HePaid instead of creating a new transfer.
- **Unknown outcomes** (timeouts, 5xx, 429) leave the payout `pending`; the scheduler retries it with the
  same key. Only definite answers move money in the ledger. Transfers still `processing` are polled.
- **Webhooks** are verified (HMAC-SHA256, constant-time compare, 5-minute timestamp window), stored by
  event id and processed once. Posting is idempotent too (`JournalEntry.reference` is unique).

### Verification and limits
| Tier | Reached by | Can do |
|---|---|---|
| 0 | sign-up | set up rules and beneficiaries; **no collection account, no payouts** |
| 1 | BVN or NIN verified (Prembly or Dojah), name matches account | collection account, savings, beneficiary payouts up to NGN 100,000/day |
| 2 | tier 1 + selfie **liveness** + face match to the ID photo | payouts up to NGN 5,000,000/day |

Payouts over the daily limit are skipped with reason `tier_limit`, and the money stays in the collection account.

### Security
- Passwords hashed with **Argon2**. Short-lived JWT access tokens (15 min) are tied to a server-side
  session, so logout and revocation take effect immediately. Refresh tokens are opaque, stored hashed and
  **rotate** on every use. Password reset uses single-use hashed codes (30 min) and signs out all sessions.
- Every resource is scoped to its owner; another user's IDs return 404.
- BVN/NIN are **encrypted at rest** (Fernet); only the last 4 digits are shown. Selfies are never stored,
  only scores. Rate limits apply to login, sign-up, password reset and KYC.
- Sensitive actions (logins, KYC, beneficiary and rule changes, manual runs) are written to an **audit
  log** (`GET /v1/me/audit-log`).
- Secrets come only from environment variables; `.env` is git-ignored and `.env.example` has placeholders.

### Notifications
Income received, split completed (or finished with issues), transfer failed or reversed, and KYC results
create in-app notifications (`/v1/notifications`) and transactional emails (ZeptoMail SMTP).

## Run locally

Requires Python 3.12+.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then fill in keys (see below)
uvicorn app.main:app --reload
```

Open http://localhost:8000/docs. SQLite is used by default locally; set `DATABASE_URL` to a Postgres URL
to use Postgres. Tables are created on start-up.

Generate the local secrets:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"                             # JWT_SECRET, CRON_SECRET
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # FIELD_ENCRYPTION_KEY
```

### Tests

```bash
pytest -q
```

The suite covers the split engine (including rounding and a conservation property), and end-to-end API
flows with in-memory HePaid and Dojah fakes: the full salary → split → transfer callbacks →
reconciliation flow, duplicate webhooks, retries after provider outages, definite failures, tier limits,
authorization between users, sessions, password reset and the polling fallback. Every money test asserts
that the books balance.

`python -m scripts.hepaid_smoke` checks the real HePaid sandbox with your test key.

## Environment variables

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres URL (Neon pooled URL on Vercel); SQLite by default locally |
| `JWT_SECRET` | Signs access tokens |
| `FIELD_ENCRYPTION_KEY` | Fernet key that encrypts BVN/NIN |
| `CRON_SECRET` | Shared secret for `/v1/internal/cron` (Vercel Cron sends it as a Bearer token) |
| `HEPAID_SECRET_KEY` | HePaid test secret key (`hp_test_sk_…`) |
| `HEPAID_WEBHOOK_SECRET` | `whsec_…` secret of the HePaid webhook endpoint. Leave empty to use polling instead |
| `KYC_PROVIDER` | `auto` (Prembly if its key is set, else Dojah), `prembly` or `dojah` |
| `PREMBLY_API_KEY` | Prembly sandbox secret key (`test_sk_…`) |
| `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` | Dojah sandbox credentials |
| `SMTP_*` | ZeptoMail SMTP settings |
| `TIER1_DAILY_PAYOUT_LIMIT_KOBO`, `TIER2_DAILY_PAYOUT_LIMIT_KOBO` | Tier limits |

## Deploy (Vercel + Neon)

1. Create a free **Neon** Postgres database and copy its **pooled** connection string.
2. Import this repo in **Vercel** (or run `vercel deploy --prod`). Vercel detects the FastAPI `app` in
   `app/main.py` and serves it as one Python function; no routing config is needed.
3. Add the environment variables above in Vercel (Project → Settings → Environment Variables), with
   `APP_ENV=production`.
4. Deploy, then open `https://<deployment>/docs`.
5. **Webhooks:** in the HePaid console, add `https://<deployment>/v1/webhooks/hepaid` and set its secret as
   `HEPAID_WEBHOOK_SECRET`. Without console access, leave the secret empty and income is picked up by
   polling (`POST /v1/collection-account/sync`, and the scheduler).
6. **Scheduler:** Vercel's free plan runs `vercel.json`'s cron once a day. For more frequent runs, the GitHub
   Action in `.github/workflows/cron.yml` calls the cron endpoint every 30 minutes. Set the repository
   secrets `PAYSPLIT_API_URL` and `PAYSPLIT_CRON_SECRET`.

Serverless notes: database connections aren't pooled in-process (Neon pools them), emails are sent inline,
and anything cut short after a response (such as an automatic split started by a webhook) is resumed by
the scheduler. This is safe because every step is idempotent.

## Sandbox notes

- **Simulating salary:** `python -m scripts.send_test_salary <api-url> <email> <password> 600000` credits the
  user's collection wallet from the HePaid sandbox balance (test key only), the way an employer paying from
  HePaid would, then syncs. A bank transfer to the account number from Monnify's bank simulator
  (https://websim.sdk.monnify.com/#/bankingapp) also works where that site is reachable.
- **Name enquiry is unavailable in HePaid test mode** (every lookup returns `invalid_recipient`). With
  test keys only, a beneficiary may be added with a client-supplied `account_name` and is flagged
  `name_verified: false`. Live keys always require a successful lookup.
- HePaid allows one open wallet per customer, so each savings wallet is opened as its own HePaid customer
  record linked to the same user.
- The sandbox gateway rejects an identical transfer (same account and amount) repeated within a short
  window ("Duplicate request"). Such payouts are marked failed and their money returns to the collection account.
- Dojah sandbox test IDs: BVN `22222222222`, NIN `70123456789`.

## Limits and next steps

- Tables are created by SQLAlchemy at start-up; a production deployment would add Alembic migrations.
- The rate limiter is in-memory per instance; production would back it with Redis.
- Extra income in a month that was already auto-split stays in the collection account until the user runs
  a manual split (one automatic split per period).
- Withdrawals from savings wallets and editing a beneficiary's bank details are out of scope. To pay a
  different account, add a new beneficiary.

## Project layout

```
app/
  main.py            FastAPI app, middleware, router wiring
  config.py, db.py   settings and database
  models.py          tables (users, wallets, rules, ledger, cycles, payouts, audit...)
  schemas.py         request/response models
  security.py        hashing, JWT, encryption, rate limiting
  routers/           auth, profile, kyc, accounts, rules, money, webhooks
  services/
    split_engine.py  pure split logic
    ledger.py        double-entry ledger
    engine.py        pay-ins, cycles, payouts, scheduler
    hepaid.py        payment gateway client + webhook signatures
    dojah.py         KYC client
    wallets.py       collection/savings wallet provisioning
    notify.py        notifications, email, audit
tests/               engine and end-to-end tests
docs/                OpenAPI spec, Postman collection, curl examples, writeups
```
