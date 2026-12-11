# Demo script (3–5 minutes)

Recorded against the live deployment with the Postman collection (set `baseUrl` to the Vercel URL).
Prepare beforehand: a fresh email signed up as "John Adamu" (the sandbox BVN's name), a terminal ready to run
`scripts/send_test_salary.py`, and Postman with the
collection imported.

| Time | Show | Say |
|---|---|---|
| 0:00 | `/docs` on the live URL | "PaySplit's backend: a documented REST API on Vercel with Neon Postgres, HePaid for payments and Dojah for KYC, each behind a provider interface so the engine never depends on a vendor. All amounts are kobo." |
| 0:20 | **Auth → Signup**, then **Me** | Tokens are saved automatically. Access tokens last 15 minutes and are tied to a session. |
| 0:40 | **Collection account → POST** before KYC | Returns `kyc_required`: unverified users can't receive or disburse. |
| 0:55 | **KYC → Identity** (BVN 22222222222), then **KYC → Status** | Tier 1, limits shown; the collection account was opened at HePaid with a real bank account number. |
| 1:20 | **Beneficiaries → Create** ×2, **Wallets → Create** | Account numbers are validated; the savings wallet is its own HePaid wallet. |
| 1:45 | **Split rules → Create** (10%, NGN 100k, NGN 50k, save NGN 200k), then **Preview** with 60,000,000 kobo | Matches the brief's example: NGN 190,000 remains. Rules over 100% are rejected. |
| 2:15 | Terminal: `python -m scripts.send_test_salary <url> <email> <password> 600000` | This is the salary arriving: NGN 600,000 credited to the collection account in the HePaid sandbox. |
| 2:35 | **Collection account → Sync** (or the webhook), then **Pay cycles → List / Get cycle** | The pay-in triggered the split automatically: transfers are `pending` at the bank, and the savings credit is `success`. A receipt email goes out per payout. |
| 3:00 | **Pay cycles → Run now** twice with the same Idempotency-Key | Same cycle returned; then `nothing_to_split`. A cycle can't run twice, and each payout's reference is HePaid's idempotency key, so nobody is paid twice. |
| 3:25 | **Dashboard**, then **Transactions** with `status=pending`, then **Statements** (CSV) | One call for the home screen: verification, balances, next split, recent activity. Double-entry ledger: reserve → settle or release; balances are summed from the ledger, never stored. |
| 3:50 | **Collection account → Reconcile** | Our ledger matches the balance HePaid holds. |
| 4:05 | **Notifications**, and the email inbox | Income received, split completed, receipts, KYC result; also retries, insufficient funds, upcoming split, monthly summary and new sign-in alerts. |
| 4:20 | **Profile → Audit log** and **Export my data**; GitHub Actions test run | Sensitive actions are audited; the tests cover duplicate webhooks, retries, failures, tier limits and authorization. |
| 4:40 | Close | "Secure, idempotent, auditable, and documented for the frontend and mobile teams." |

Tip: if a transfer is still `pending`, call **Webhooks & jobs → Cron** (with the cron secret) to poll
HePaid and show it settle.
