# Demo script (3–5 minutes)

Recorded against the live deployment with the Postman collection (set `baseUrl` to the Vercel URL).
Prepare beforehand: a fresh email signed up as "John Adamu" (the sandbox BVN's name), a terminal ready to run
`scripts/send_test_salary.py`, and Postman with the
collection imported.

| Time | Show | Say |
|---|---|---|
| 0:00 | `/docs` on the live URL | "PaySplit's backend: a documented REST API on Vercel with Neon Postgres, HePaid for payments and Dojah for KYC, each behind a provider interface so the engine never depends on a vendor. All amounts are kobo." |
| 0:15 | **Auth → Signup** (first/last name, password + confirm), then **Dashboard** | Dashboard is `403 email_unverified`. Enter the emailed code at **Auth → Verify email**: now it opens, with onboarding prompts. |
| 0:40 | **Profile → Update** (country NG, phone), **Wallets → Create**, **Split rules → Create** | Set-up works before KYC: the wallet is pending, the rule is a draft. **Activate** answers `kyc_required`, and so does the salary account. |
| 1:00 | **KYC → Identity** (BVN 22222222222), then **KYC → Status** | Status `approved`; the salary account opened at HePaid with a real account number, and the earlier wallet opened too. |
| 1:20 | **Beneficiaries → Create**, rules for Tithe 10%, Mum, Brother, Save; a second rule for Mum | One rule per destination: `409 destination_has_rule` points to the existing rule. Rules are reviewed, then activated. |
| 1:45 | **Split rules → Preview** with 60,000,000 kobo; **Profile → Pay schedule** (expected day 25) | The brief's example: NGN 190,000 remains. The expected date is only an estimate: it never starts a split. |
| 2:05 | **Admin → Login**, **Overview**, **Users**, then **Admin → Pay-ins** for this user (NGN 600,000) | The admin is a separate account and token. The test salary goes through HePaid, is confirmed from HePaid's records, and the real split runs. |
| 2:35 | The run's split, then **Pay cycles → Get cycle** as the user | Each rule: requested, available and allocated amounts, status or skip reason, remainder. Status is `pending` while transfers are at the bank, then `successful` or `partially_completed`. |
| 3:00 | **Pay cycles → Preview** and **Run now** with the same Idempotency-Key twice | `nothing_to_split`: a salary is never split twice, and each payout's reference is HePaid's idempotency key. |
| 3:20 | **Dashboard**, **Wallets → Get** (target progress), **Move to salary** | This month's salary vs allocations; the move back is an internal movement, not new income. |
| 3:45 | **Transactions** filtered by type, **Receipt (PDF)**, **Statements (PDF)** | Double-entry ledger; balances are summed from it; statements reconcile. |
| 4:05 | **Collection account → Reconcile**, **Notifications**, **Notification preferences**, email inbox | Ledger matches HePaid. Optional emails can be switched off; failed-transfer alerts can't. |
| 4:25 | **Profile → Audit log**; GitHub Actions test run; `docs/prd-coverage.md` | Every FR from the PRD mapped to an endpoint, with tests for duplicates, retries, limits and access. |
| 4:45 | Close | "Secure, idempotent, auditable, and documented for the frontend, mobile and admin teams." |

Tip: if a transfer is still `pending`, call **Webhooks & jobs → Cron** (with the cron secret) to poll
HePaid and show it settle.
