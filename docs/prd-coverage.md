# PRD v1.2 coverage

How each functional requirement maps to the API. "Client" marks the parts that belong to the web or mobile
app (screens, copy, camera permissions); the API provides the data and enforces the rules behind them.

| FR | Requirement | Where |
|---|---|---|
| 01 | Register (first/last name, email, password, confirm) and verify email | `POST /v1/auth/signup` (passwords must match; duplicate email 409), `POST /v1/auth/email/verify` (6-digit code, 30 min, 5 tries), `POST /v1/auth/email/resend` (rate limited). Everything else answers 403 `email_unverified` until verified |
| 02 | Dashboard after verification; resume onboarding | `GET /v1/onboarding` (each step, next step, what stays locked); `GET /v1/dashboard` includes it. Completed steps are never repeated |
| 03 | Country and phone | `GET /v1/countries`, `PATCH /v1/me` (phone validated for the country, stored as +234...) |
| 04 | Regional identity verification and liveness | `POST /v1/kyc/identity` uses the profile country's documents (Nigeria: BVN or NIN), `POST /v1/kyc/liveness`; `app/regions.py` configures other jurisdictions' fields. Camera and instructions: client |
| 05 | Verification statuses | `GET /v1/kyc/status`: not_started, in_progress, pending_review, action_required, approved, rejected, reverification_required, with the next step; ID numbers shown as last 4 only |
| 06 | Backend-enforced eligibility | Before KYC: wallets, beneficiaries and draft rules allowed. Activation, salary account, splits, transfers and wallet moves answer 403 `kyc_required`. Limits still apply after KYC |
| 07 | Dedicated salary account | Opened at HePaid on KYC approval (`GET/POST /v1/collection-account`); pay-ins recorded once by provider reference; split only after the credit is recorded |
| 08 | Expected salary date | `PUT /v1/me/pay-schedule` (`expected_salary_day` 1-31, last day in short months). Dashboard: expected date, `salary_status` received / awaited / expected. Never triggers a split (tested) |
| 09 | Wallets | `POST/PATCH/DELETE /v1/wallets`: name, category, optional target, description; starts at zero; can't delete with money or pending moves |
| 10 | Wallet details | `GET /v1/wallets/{id}`: balance, target progress (informational), totals allocated and moved back, pending, linked rule, recent activity |
| 11 | Move to Salary Account | `GET` (review: source, destination, amount, fee) and `POST /v1/wallets/{id}/move-to-salary` (Idempotency-Key, balance checked, recorded as an internal movement) |
| 12 | Beneficiaries | `POST/PATCH/DELETE /v1/beneficiaries`: name, category, bank, account number, narration; account name from bank lookup; bank changes re-checked; history kept |
| 13 | Beneficiary details | `GET /v1/beneficiaries/{id}`: masked number (`?reveal=true`, audited), linked rule, transfers with receipts |
| 14 | Create rule, one per destination | `POST /v1/rules` (draft; 409 `destination_has_rule` with the existing rule's id) |
| 15 | Allocation and priority | Fixed or percentage of the original salary; priority 1-10, ties to the older rule; never more than the funds |
| 16 | Review and activate | `GET /v1/rules/{id}` (review, `can_execute`, `blocked_reason`), `POST /v1/rules/{id}/activate` (needs KYC; checks the rule set) |
| 17 | Manage rules | `GET /v1/rules?status=`, `PUT`, `pause`, `resume`, `DELETE` (history kept); execution history on the rule |
| 18 | Automatic and Run Now | Auto split per confirmed pay-in; `GET /v1/cycles/preview` then `POST /v1/cycles/run` (Idempotency-Key, trigger `manual`); never splits money twice |
| 19 | Insufficient funds and remainder | Skipped whole, with requested and available amounts; later rules still tried; statuses successful / partially_completed / failed / pending; remainder stays in the salary account |
| 20 | Split history | `GET /v1/cycles`, `GET /v1/cycles/{id}`: salary, to wallets, to beneficiaries, in flight, remaining, each rule's result |
| 21 | Dashboard | `GET /v1/dashboard`: salary account, this month's salary and allocations, wallet totals, remaining salary, expected dates, Run Now availability, recent activity, prompts |
| 22 | Transaction history | `GET /v1/transactions`: type, status, wallet/beneficiary, dates, text search; each with reference, source, destination, status |
| 23 | Details, receipts, statements | `GET /v1/transactions/{id}`, `GET /v1/payouts/{id}/receipt?format=pdf`, `GET /v1/statements?format=csv|pdf` (totals reconcile with the lines) |
| 24 | Notification preferences and emails | `GET/PUT /v1/me/notification-preferences`; emails for verification and welcome, verification results, salary received, receipts, failed transfers, monthly summary |
| 25 | Profile and settings | `GET/PATCH /v1/me` (name and country locked after KYC), salary account, pay schedule, sessions, password |
| 26 | Access control and privacy | Owner-scoped resources (404 otherwise), encrypted ID numbers, masked accounts, redacted logs, audit log, data export |
| 27 | Double-entry ledger | `app/services/ledger.py`: balanced entries, unique references, balances derived from lines, reversals as new entries |
| 28 | No duplicates, safe failures | Provider idempotency keys per payout and movement, uncertain results retried with the same key, failed transfers released back |
| 29 | Admin access | `POST /v1/admin/auth/login`, `logout`, `password/forgot`, `password/reset`; separate token type; all actions audited |
| 30 | Users and overview | `GET /v1/admin/overview`, `GET /v1/admin/users` (search, verification, pay-in eligibility with reason), `GET /v1/admin/users/{id}` |
| 31 | Salary transactions and configuration | `GET /v1/admin/salary-transactions` (user, date, status, test filters), `GET /v1/admin/executions/{id}` |
| 32 | Test salary pay-ins | `GET /v1/admin/users/{id}/pay-in-review`, `POST /v1/admin/pay-ins` (sandbox only, eligible users only, confirmed from the provider, real split), `GET /v1/admin/runs` |
| 33 | Admin profile | `GET/PATCH /v1/admin/me` (first name, last name, phone), `POST /v1/admin/me/password` |

Tests for these live in `tests/test_onboarding.py`, `test_rules.py`, `test_destinations.py`, `test_records.py`,
`test_admin.py`, alongside the original flow tests.
